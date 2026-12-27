"""Which ticket a thread works on, and how far its record says it is.

This is the one place for it: the list of threads, the packet for a new piece and the tickets themselves all ask here. Nobody has to
say it. It is read from what is there anyway: the order, the title, the record of the piece, a work item that was begun, the branch,
and the thread that gave the work. Only what names a ticket as the thread's own counts. An order that merely mentions one says nothing
about whose it is, and then the thread has none.

Each of these places speaks when it changes. The one that spoke last counts, so whoever goes on to the next piece takes its ticket
along, and an old title doesn't hold them back."""

import json
import re
import sqlite3
from collections.abc import Collection, Iterable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    desk,
    migration_view,
    neighbours_list,
    paths,
    t3_runs,
    threads,
    work,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row

KEY: Final = threads.TICKET
PAGES: Final = 10
"""So many published pages of one ticket are told, the last ones."""
STEPS: Final = 40
"""So many steps of one record are told. Nobody reads more of them on a ticket."""
_LETTERS: Final = 400
ORDER: Final = ".lane/ORDER.md"
"""Where a thread that a ticket has started writes what exactly is to be built."""
ORDER_LETTERS: Final = 8000
"""So long an order may be. What is longer nobody reads on a phone."""
_HEAD: Final = 3000
"""So much of a file is read. What it is about stands at its beginning."""
_FEW: Final = 1000
"""The same of a message."""
_BEGINS: Final = 1500
"""So much of a message is asked whether it gives a new piece. Some have a megabyte of quotes in them."""
_T3_OWN: Final = re.compile(
    r"^\s*<t3_code_instructions>.*?</t3_code_instructions>\s*", re.S
)
_LATE: Final = 60
"""So many messages of a thread are read at the first look. One thread has nearly 10,000, and the last orders stand at the end."""
_MANY: Final = 2000
"""So many new messages of all threads are read in one look. What is left over comes at the next one."""
_KEPT_S: Final = 60 * 86_400
_KEYS: Final = "\tkeys"
_PAGES: Final = "\tpages"
_COMMITS: Final = "\tcommits"
_LINK: Final = 500
_ALONE: Final = r"(?!\s*(?:,|/|\.\.|…|–|-|and\b|or\b|to\b)\s*(?:and\s+|or\s+)?(?:[A-Z][A-Z0-9]+-)?\d)"
"""It isn't one of several: `ABC-1, ABC-2` or `ABC-1..9` gives nobody one of them."""
_ONE: Final = re.compile(rf"{KEY.pattern}{_ALONE}")
_FORM: Final = re.compile(rf"\bticket[:\s]+[`*\[(]*([A-Z][A-Z0-9]{{1,15}}-\d{{1,6}})\b{_ALONE}", re.I)  # fmt: skip
"""`ticket ABC-1`."""
_FILE: Final = re.compile(
    r"\border\b[^\n]{0,80}?((?:~|/)[^\s`'\"()<>]+\.md)\b|((?:~|/)[^\s`'\"()<>]+\.md)[^\n]{0,20}\bis your order\b",
    re.I,
)
_BEGINS_WITH: Final = re.compile(rf"\W*({KEY.pattern}){_ALONE}")
"""`ABC-1: what it does`, as the title of a commit."""
_BOX: Final = re.compile(r"\[([ xX])\]\s+(.+?)(?=\s*(?:[·|;]|\s-)?\s*\[[ xX]\]\s|\s*$)")
"""One step of a record. Several can stand on one line."""
_BOXES: Final = re.compile(r"^\s*(?:[-*+]|\d+[.)])?\s*\[[ xX]\]\s")
_RECORDS: Final = (".lane/PIECE.md", "PIECE.md")

_T3: Final = "orchestration_v2_projection_messages"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _T3: dict.fromkeys(("message_id", "thread_id", "role", "updated_at", "payload_json"), "TEXT")
}  # fmt: skip
_INDEXES: Final = {_T3 + "_latest_user_idx": ("thread_id", "updated_at", "message_id")}
_SAID: Final = "SELECT m.thread_id, m.updated_at, CASE WHEN json_valid(m.payload_json) THEN json_extract(m.payload_json, '$.text') END"
_NEW: Final = f"""
    {_SAID} FROM json_each(?1) j CROSS JOIN {_T3} m INDEXED BY {_T3}_latest_user_idx
        ON m.thread_id = json_extract(j.value, '$[0]') AND m.role = 'user' AND m.updated_at > json_extract(j.value, '$[1]') ORDER BY m.updated_at LIMIT {_MANY}
"""
_OF_ONE: Final = f"SELECT message_id FROM {_T3} INDEXED BY {_T3}_latest_user_idx WHERE thread_id = j.value AND role = 'user' ORDER BY updated_at"  # fmt: skip
_FIRST: Final = f"""
    {_SAID} FROM json_each(?1) j CROSS JOIN {_T3} m
        ON m.message_id IN (SELECT * FROM ({_OF_ONE} LIMIT 1) UNION SELECT * FROM ({_OF_ONE} DESC LIMIT {_LATE}))
     ORDER BY m.updated_at
"""


class Of(NamedTuple):
    """The ticket of a thread, since when it is that, and whether it belongs to whoever gave the thread its work."""

    ticket: str
    since: float
    helps: bool


def store(state: Path) -> Path:
    return state / "tickets" / "of.sqlite3"


def _all(state: Path) -> Row:
    with migration_view.opened(store(state), 0.25) as db:
        ask = "SELECT name, said FROM kept WHERE json_valid(said) AND json_type(said) = 'object'"  # fmt: skip
        rows = db.execute(ask).fetchall() if db else []
    return {name: json.loads(said) for name, said in rows}


# ---- What a text says ---------------------------------------------------------------------------------------------------


def _ours(found: Iterable[str], keys: Collection[str]) -> list[str]:
    """Only a ticket of a project that Colophon has. `UTF-8` and `SHA-256` look like one."""
    return list(dict.fromkeys(one for one in (x.upper() for x in found) if one.rpartition("-")[0] in keys))  # fmt: skip


def heading(text: str, keys: Collection[str]) -> str:
    """The ticket in the first line that says something. If it names several, the first is the one in hand: `(ABC-7, before that ABC-3)`."""
    line = next((line for line in text.splitlines() if line.strip()), "")
    return next(iter(_ours(KEY.findall(line[:_LETTERS]), keys)), "")


def given(text: str, keys: Collection[str]) -> str:
    """The ticket that an order gives: as `ticket ABC-1`, or in its first line if it names only that one. If the order is a file, the
    file says it, and what the message mentions beside it counts for nothing."""
    top = text[:_FEW]
    if (file := _FILE.search(top)) and (body := _read(file[1] or file[2])):
        top = body
    if len(named := _ours(_FORM.findall(top), keys)) == 1:
        return named[0]
    line = next((line for line in top.splitlines() if line.strip()), "")[:_LETTERS]
    first = _ours(KEY.findall(line), keys)
    return first[0] if len(first) == 1 and _ours(_ONE.findall(line), keys) else ""


def _read(name: str) -> str:
    """The beginning of a file of ours that a message names. Nothing outside the home folder is opened for that."""
    with suppress(OSError, ValueError, RuntimeError):
        file = Path(name).expanduser().resolve()
        if file.is_relative_to(paths.resolve().home) and file.is_file():
            with file.open(encoding="utf-8", errors="replace") as lines:
                return lines.read(_HEAD)
    return ""


def steps(text: str) -> list[tuple[str, bool]]:
    """The steps of a record and which of them are ticked. A step can go on in the next lines."""
    found: list[tuple[str, bool]] = []
    open_ = False
    for line in text.splitlines():
        if _BOXES.match(line):
            found += [(said.strip(" -·*"), box != " ") for box, said in _BOX.findall(line)]  # fmt: skip
            open_ = True
        elif open_ and line.startswith("  ") and line.strip() and found:
            said, done = found[-1]
            found[-1] = (f"{said} {line.strip()}", done)
        else:
            open_ = False
    return [(threads.one_line(said, _LETTERS), done) for said, done in found if said][:STEPS]  # fmt: skip


# ---- What this machine knows of its threads -----------------------------------------------------------------------------


def _record(thread: threads.Thread) -> tuple[str, float]:
    """The record of the piece in the thread's own worktree, and when it was written. In a folder that several share nobody can say
    whose it is."""
    for name in _RECORDS if thread.folder else ():
        with suppress(OSError, ValueError):
            file = Path(thread.folder) / name
            when = file.stat().st_mtime
            with file.open(encoding="utf-8", errors="replace") as lines:
                return lines.read(1 << 18), when
    return "", 0.0


def written(thread: threads.Thread) -> str:
    """The order for its ticket that a thread has written which a ticket has started (`ticket_starts`). Only while it rests: until then it
    may be in the middle of it."""
    if not thread.id.startswith(desk.MADE) or not thread.folder or thread.state != "completed":  # fmt: skip
        return ""
    with suppress(OSError):
        with (Path(thread.folder) / ORDER).open(encoding="utf-8", errors="replace") as lines:  # fmt: skip
            return lines.read(ORDER_LETTERS).strip()
    return ""


def _speaks(thread: threads.Thread, last: Row, orders: list[tuple[float, str]], started: tuple[str, float], commit: tuple[str, float], record: tuple[str, float], keys: Collection[str], now: float) -> Row:  # fmt: skip
    """What each place says now, and which of them spoke last."""
    from harness_core import packet

    first = not last
    said: Row = {
        "title": heading(thread.title, keys),
        "record": heading(record[0], keys),
        "work": next(iter(_ours([started[0]], keys)), ""),
        "commit": next(iter(_ours([commit[0]], keys)), ""),
        "branch": "",
        "order": last.get("order", ""),
        "new": last.get("new", 0.0),
    }
    named = _ours(re.findall(r"(?<![a-z0-9])[a-z][a-z0-9]{1,15}-\d{1,6}(?![a-z0-9])", thread.branch, re.I), keys)  # fmt: skip
    said["branch"] = named[0] if len(named) == 1 else ""
    if first and orders:
        said["order"] = given(orders[0][1], keys)
    new: list[tuple[float, str]] = []
    for when, whole in orders[1:] if first else orders:
        text = _T3_OWN.sub("", whole)[:_BEGINS]
        if packet.moment(text) == packet.NEW:
            new.append((when, packet.new_ticket(text, keys) or given(text, keys)))
    if first:
        since = orders[0][0] if orders else thread.last or now
        ticket = said["title"] or said["record"] or said["order"] or said["branch"]
        if new:
            # The title may still be that of the first piece, and the record too, unless it was written since.
            since, ticket = new[-1]
            ticket = ticket or (said["record"] if record[1] > since else "")
        if said["work"] and started[1] >= (new[-1][0] if new else 0):
            ticket, since = said["work"], started[1]
        if said["commit"] and commit[1] >= since:
            ticket, since = said["commit"], since if ticket in ("", said["commit"]) else commit[1]  # fmt: skip
    else:
        ticket, since = last.get("ticket", ""), last.get("since", now)
        spoke = [(when, name) for when, name in new]
        for place, when in (("branch", now), ("title", now), ("record", now), ("work", started[1] or now), ("commit", commit[1] or now)):  # fmt: skip
            # That one no longer names a ticket ends nothing: a branch goes, and the work goes on.
            if said[place] and said[place] != last.get(place, ""):
                spoke.append((when, said[place]))
        if spoke:
            since_, ticket_ = max(spoke, key=lambda one: one[0])
            if ticket_ != ticket:
                # What had no ticket until its commit named one has belonged to that from the beginning.
                since = since if not ticket and ticket_ == said["commit"] else since_
                ticket = ticket_
    if new:
        said["order"], said["new"] = new[-1][1], new[-1][0]
    return {**said, "ticket": ticket, "since": since}


def _orders(ids: Mapping[str, str]) -> tuple[dict[str, list[tuple[float, str]]], dict[str, str]]:  # fmt: skip
    """What was written to each of these threads since the time that stands behind it: at the first look its first message and the last
    ones. With it the time up to which it was read, as T3 writes it."""
    found: dict[str, list[tuple[float, str]]] = {thread: [] for thread in ids}
    until = dict(ids)
    known = {thread: since for thread, since in ids.items() if since}
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=("json_extract", "json_valid")) as db:  # fmt: skip
        rows = (
            db.execute(_NEW, (json.dumps([*known.items()]),)).fetchall()
            if known
            else []
        )
        if known.keys() != ids.keys():
            rows += db.execute(_FIRST, (json.dumps(sorted(ids.keys() - known)),)).fetchall()  # fmt: skip
    for thread, at, text in rows:
        found[thread].append((threads._seconds(at), str(text or "")))  # pyright: ignore[reportPrivateUsage]
        until[thread] = at
    return found, until


def _began(config: paths.HarnessPaths, open_: Collection[threads.Thread]) -> dict[str, tuple[str, float]]:  # fmt: skip
    """The ticket of the work item that each thread has begun. Whoever has several open works on one of them, and nobody can say which."""
    found: dict[str, tuple[str, float]] = {}
    # harness: allow-loop-io one small store for each project with open threads
    for root in sorted({one.root for one in open_ if one.root}):
        with suppress(HarnessError, OSError, sqlite3.Error):
            mine = [one.id for one in open_ if one.root == root]
            found |= {id_: its[0] for id_, its in work.begun_tickets(config, Path(root), mine).items() if len(its) == 1}  # fmt: skip
    return found


def everywhere(config: paths.HarnessPaths, open_: Collection[threads.Thread], heard: Collection[str], now: float) -> Row:  # fmt: skip
    """What this machine tells the others. `heard` are the projects that another machine has named. Without a project in Colophon
    nothing is read and nothing is said."""
    known = _all(config.state)
    own: list[str] = known.get(_KEYS, {}).get("keys", [])
    keys = {*own, *heard}
    if not keys:
        return {}
    said: Row = {
        "threads": look(config, open_, keys, now),
        "keys": own,
        "pages": known.get(_PAGES, {}),
        # harness: allow-loop-io one small file for each thread that a ticket has started
        "orders": {one.id: text for one in open_ if (text := written(one))},
    }
    with suppress(HarnessError, sqlite3.Error, OSError):
        # If T3 is just being replaced, or keeps no Stop, this is missing, and `neighbours_look` says so. All else holds.
        said["rests"] = {id_: rest._asdict() for id_, rest in threads.rests([one.id for one in open_]).items()}  # fmt: skip
    return said


def look(config: paths.HarnessPaths, open_: Collection[threads.Thread], keys: Collection[str], now: float) -> Row:  # fmt: skip
    """The ticket of each thread of this machine, since when, whether it only helps there, and the steps of its record."""
    state = config.state
    kept = _all(state)
    before = json.dumps(kept, sort_keys=True)
    began = _began(config, open_)
    commits = kept.get(_COMMITS, {})
    try:
        orders, until = _orders({one.id: str(kept.get(one.id, {}).get("until", "")) for one in open_})  # fmt: skip
    except HarnessError, sqlite3.Error, OSError:
        # T3 is just being replaced. What was known stays, and the next look reads on from there.
        orders, until = {}, {}
    said: Row = {}
    for one in open_:
        last: Row = kept.get(one.id, {})
        if not last and not orders.get(one.id):
            continue
        record = _record(one)
        row = _speaks(one, last, orders.get(one.id, []), began.get(one.id, ("", 0.0)), tuple(commits.get(one.id, ("", 0.0))), record, keys, now)  # fmt: skip
        row["until"] = until.get(one.id) or last.get("until", "")
        row["parent"], row["at"] = one.parent, now
        kept[one.id] = {**row, "at": last.get("at", now) if {**last, "at": 0} == {**row, "at": 0} else now}  # fmt: skip
        # A record of the piece before says nothing about this one.
        fits = row["ticket"] and row["record"] in ("", row["ticket"]) and record[1] >= row["since"]  # fmt: skip
        said[one.id] = {"steps": steps(record[0]) if fits else []}
    for id_ in said:
        found = _of(kept, id_)
        said[id_] = {"ticket": found.ticket, "since": found.since, "helps": found.helps, "steps": [] if found.helps else said[id_]["steps"]}  # fmt: skip
    if json.dumps(kept, sort_keys=True) != before:
        old = [name for name, one in kept.items() if name not in said and now - one.get("at", now) > _KEPT_S]  # fmt: skip
        with migration_view.writing(state, store(state)) as db:
            # What isn't about a thread is written by others, perhaps just now.
            neighbours_list.keep_all(db, now, {name: one for name, one in kept.items() if name[0] != "\t"})  # fmt: skip
            db.executemany("DELETE FROM kept WHERE name = ?", [(name,) for name in old])
    return {id_: one for id_, one in said.items() if one["ticket"]}


def knows(state: Path, keys: Collection[str], now: float) -> None:
    """The projects that Colophon has. One machine asks it, and tells the others."""
    with migration_view.writing(state, store(state)) as db:
        neighbours_list.keep_all(db, now, {_KEYS: {"keys": sorted(keys)}})


def handed(state: Path, thread: str, title: str, now: float) -> None:
    """This thread has just handed in a commit with this title. If the title begins with a ticket, nothing says more surely whose it is."""
    if not (named := _BEGINS_WITH.match(title)):
        return
    with migration_view.writing(state, store(state)) as db:
        row = db.execute("SELECT said FROM kept WHERE name = ?", (_COMMITS,)).fetchone()
        before: Row = json.loads(row[0]) if row else {}
        its = {who: one for who, one in before.items() if now - one[1] < _KEPT_S}
        neighbours_list.keep_all(db, now, {_COMMITS: {**its, thread: [named[1], now]}})


def published(state: Path, thread: str, link: str, now: float) -> None:
    """This thread has just published a page. It belongs to what has come out of its ticket."""
    if not (ticket := of(state, thread).ticket):
        return
    with migration_view.writing(state, store(state)) as db:
        row = db.execute("SELECT said FROM kept WHERE name = ?", (_PAGES,)).fetchone()
        before: Row = json.loads(row[0]) if row else {}
        pages = {key: its for key, its in before.items() if now - its[-1][1] < _KEPT_S}
        its = [one for one in pages.get(ticket, []) if one[0] != link]
        pages[ticket] = [*its, [link, now]][-PAGES:]
        neighbours_list.keep_all(db, now, {_PAGES: pages})


def _of(kept: Row, thread: str) -> Of:
    """Its own ticket, or else that of whoever gave it the work."""
    seen: set[str] = set()
    who = thread
    while who and who not in seen and (row := kept.get(who)):
        seen.add(who)
        if row.get("ticket"):
            return Of(row["ticket"], float(row["since"]), who != thread)
        if row.get("new"):
            # It was given a piece that names no ticket, so that of its lead isn't its own either.
            break
        who = row.get("parent", "")
    return Of("", 0.0, False)


def of(state: Path, thread: str) -> Of:
    """The ticket of one thread of this machine, as of the last look."""
    try:
        return _of(_all(state), thread)
    except sqlite3.Error, OSError, HarnessError, ValueError, TypeError:
        return Of("", 0.0, False)


def _lines(said: object) -> str:
    """A text of several lines without anything that a screen would take for a command."""
    return "".join(one for one in str(said)[:ORDER_LETTERS] if one == "\n" or one.isprintable())  # fmt: skip


def plain(said: Any, text: Any, id_: Any, time_: Any) -> Row:
    """What a machine says of this, in the form in which it may be kept."""
    return {
        "threads": {
            id_(thread): {
                "ticket": text(30)(one["ticket"]),
                "since": time_(one["since"]),
                "helps": bool(one["helps"]),
                "steps": [[text(_LETTERS)(step), bool(done)] for step, done in one["steps"][:STEPS]],
            }
            for thread, one in said.get("threads", {}).items()
        },
        "keys": [text(30)(key) for key in said.get("keys", [])],
        "pages": {
            text(30)(key): [[text(_LINK)(link), time_(at)] for link, at in its[-PAGES:]]
            for key, its in said.get("pages", {}).items()
        },
        "orders": {id_(thread): _lines(order) for thread, order in said.get("orders", {}).items()},
        "rests": {
            id_(thread): {
                "at": time_(one["at"]),
                "by": "\t".join(map(id_, one["by"].split("\t"))) if one["by"] else "",
                "why": text(_LETTERS)(one["why"]),
                "until": time_(one["until"]),
            }
            for thread, one in said.get("rests", {}).items()
        },
    }  # fmt: skip
