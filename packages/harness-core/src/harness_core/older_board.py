import json
import re
import sqlite3
import time
import uuid
from bisect import bisect_left, insort
from collections import Counter, defaultdict, deque
from collections.abc import Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from heapq import heappop, heappush, merge
from itertools import batched, count, groupby, islice, zip_longest
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    colophon_tickets,
    desk,
    kept_messages,
    older,
    older_told,
    pieces,
    threads,
    ticket_back,
    ticket_marks,
    ticket_of,
    ticket_shows,
    ticket_writer,
    who_hears,
)
from harness_core.colophon_tickets import TicketCallError
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.neighbours_list import digest
from harness_core.older import (
    FOUND,
    GROUP,
    LIVE,
    NO,
    NONE,
    OLD,
    WEIGHTS,
    Fault,
    Word,
)
from harness_core.older_told import Notice
from harness_core.threads import Address
from harness_core.ticket_writer import BROKEN, FAULTS

LABEL: Final = "older-faults"
REST: Final = "Known faults that nobody has sorted yet"
_REST: Final = re.compile(r"^(?:Older|Known) faults\b.*\bnobody has sorted yet(?:, part \d+)?$")
MOST: Final = 25
_GONE: Final = "was removed"
_SUBJECT: Final = "Known faults that were there before the work in which somebody saw them"
_OUTCOME: Final = "Every line is ticked, each because its repair is live or because it was no fault."
_ABOUT: Final = (
    "Each line below is one known fault, with its place and the day on which it happens. Whoever works here repairs the cause once. A line is "
    "ticked by itself when a commit that names its number is live, or when somebody has said why it is no fault."
)
_LOOSE: Final = "These faults belong to no group yet. Whoever takes one looks here first for others with the same cause, and puts them into one ticket."
_TITLE: Final = re.compile(rf"^(?:{'|'.join(WEIGHTS)}) (?:· |from a reading of )")
_HOUR, _DAY = 3600, 86_400
TRIES: Final = 4
_KEEPS: Final = ("id", "kind", "title", "note", "state", "human_required", "proof_required", "evidence")
_WORK_PAGES: Final = 10


def _header(row: Row) -> Row:
    return {
        "version": row["version"],
        "category": row["status_category"],
        "summary": row["summary"],
        "ref": row.get("client_ref") or "",
        "group": LABEL in (row.get("labels") or ()),
        "parent": row.get("parent") or "",
        "ended": row.get("resolved_at") or "",
    }


def _issues(asked: str) -> list[Row]:
    return pieces.known(colophon_tickets.call(["issue", "list", asked, "--all", "--limit", "200", "--json"], timeout=90), "key", "version", "status_category")


def _coverage(project: str, known: set[str]) -> dict[str, Row]:
    rows = _issues(f"project = {project} AND statusCategory != done")
    missing = known - {row["key"] for row in rows}
    for some in batched(sorted(missing), 100):
        closed = _issues(f"key in ({', '.join(some)})")
        if {row["key"] for row in closed} != set(some):
            raise HarnessError("older_incomplete")
        rows.extend(closed)
    found: dict[str, Row] = {}
    for row in rows:
        key, version = row["key"], row["version"]
        total, done = row["work"]["todo_count"], row["work"]["todo_done"]
        if (
            not ticket_of.KEY.fullmatch(key)
            or key in found
            or key.rpartition("-")[0] != project
            or row["project"] != project
            or (row["status_category"] == "done") != (key in missing)
            or type(version) is not int
            or version <= 0
            or type(total) is not int
            or type(done) is not int
            or not 0 <= done <= total
        ):
            raise HarnessError("older_incomplete")
        found[key] = _header(row) | {"total": total, "open": 0 if key in missing else total - done}
    return found


def _todos(project: str, issues: Mapping[str, Row]) -> dict[str, Row]:
    found: dict[str, Row] = {key: {} for key in issues}
    lines = pieces._pages("delivery", "todos", "--project", project, of="todos")[0]  # pyright: ignore[reportPrivateUsage]
    for line in lines:
        key, id_ = line["key"], line["id"]
        if (
            line["project"] != project
            or type(line["issue_version"]) is not int
            or line["issue_version"] != issues[key]["version"]
            or not isinstance(id_, str)
            or not id_
            or id_ in found[key]
            or line["state"] not in ("open", "in_progress")
        ):
            raise HarnessError("older_incomplete")
        found[key][id_] = [line["state"], line["title"]]
    if any(len(found[key]) != issue["open"] for key, issue in issues.items()):
        raise HarnessError("older_incomplete")
    return found


def _work_page(key: str, issue: Row, todos: Row, scan: Row) -> None:
    cursors: list[str] = scan.setdefault("cursors", [])
    more = ["--cursor", cursors[-1]] if cursors else []
    page = colophon_tickets.call(["work", "list", key, *more, "--limit", "200", "--issue-version", str(issue["version"])])
    if page["key"] != key or type(page["issue_version"]) is not int or page["issue_version"] != issue["version"]:
        raise HarnessError("older_incomplete")
    items: list[Row] = scan.setdefault("items", [])
    rows = pieces.known(page["items"], "id", "kind", "state", "title")
    if any(not isinstance(row["id"], str) or not row["id"] or not isinstance(row.get("note") or "", str) for row in rows):
        raise HarnessError("older_incomplete")
    items.extend({name: row[name] for name in _KEEPS if row.get(name)} for row in rows)
    if cursor := page["next"]:
        if not rows or cursor in cursors or not isinstance(cursor, str):
            raise HarnessError("older_incomplete")
        cursors.append(cursor)
        return
    active = {row["id"]: [row["state"], row["title"]] for row in items if issue["category"] != "done" and row["kind"] == "todo" and row["state"] != "done"}
    if active != todos or sum(row["kind"] == "todo" for row in items) != issue["total"] or len({row["id"] for row in items}) != len(items):
        raise HarnessError("older_incomplete")
    del scan["cursors"]
    scan["numbers"] = [number for row in items if row["id"] in active and (fault := older.read(row)) for number in fault.numbers]


@dataclass
class Ticket:
    key: str
    row: Row
    items: dict[str, Row]
    was: dict[str, Fault]
    now: dict[str, Fault]
    after: set[str] = field(default_factory=set[str])
    active: Ticket | None = None

    @classmethod
    def of(cls, key: str, row: Row, items: Sequence[Row], open_: Mapping[str, Sequence[Any]]) -> Ticket:
        its = [one for item in items if item["kind"] == "todo" and (one := older.read(item))]
        was = {one.id: one._replace(weight=one.weight or "MEDIUM") for one in its}
        now = was | {one.id: one._replace(weight=open_[one.id][0]) for one in its if not one.weight and one.id in open_}
        now |= {id_: one._replace(how="", of="") for id_, one in now.items() if one.how == OLD and not one.done}
        ticket = cls(key, row, {one["id"]: one for one in items}, {**now} if row["category"] == "done" else was, now)
        if not ticket.shut and len(its) != len(was):
            settled = {one.id for one in its if one.done}
            if any(not one.done and one.id in settled for one in its):
                ticket.active = cls.of(key, row, [item for item in items if item.get("state") != "done"], open_)
        return ticket

    @property
    def project(self) -> str:
        return self.row.get("project") or self.key.rpartition("-")[0]

    @property
    def shut(self) -> bool:
        return self.row["category"] == "done"

    @property
    def newest(self) -> tuple[bool, str, int]:
        number = self.key.rpartition("-")[2]
        return not self.shut, self.row.get("ended", ""), int(number) if number.isdecimal() else 0

    def open(self) -> list[Fault]:
        return [one for one in self.now.values() if not one.done]


type _Position = tuple[int, int, str, str]
type _Location = tuple[str, str, str, str, int]


def _location(project: str, one: Fault) -> _Location:
    return project, one.repo, one.path, one.place, 0 if one.place else one.line // (older.NEAR_LINES + 1)


class _Descriptions:
    def __init__(self) -> None:
        self.exact = defaultdict[tuple[str, ...], list[_Position]](list)
        self.terms = defaultdict[int, dict[str, list[_Position]]](dict)

    def update(self, position: _Position, text: str, *, remove: bool = False) -> None:
        lists = [self.exact[older.spelling(text)]]
        words = pieces.words(text)
        if older.required_words(len(words)):
            by_word = self.terms[len(words)]
            lists.extend(by_word.setdefault(word, []) for word in words)
        for rows in lists:
            if remove:
                rows.pop(bisect_left(rows, position))
            else:
                insort(rows, position)

    def candidates(self, text: str) -> Iterable[_Position]:
        lists = [self.exact.get(older.spelling(text), [])]
        words = pieces.words(text)
        if older.required_words(len(words)):
            for size, by_word in self.terms.items():
                needed = older.required_words(min(size, len(words)))
                may_differ = len(words) - needed
                rarest = sorted((by_word.get(word, []) for word in words), key=len)
                lists.extend(rarest[: may_differ + 1])
        return (position for position, _ in groupby(merge(*lists)))


class _Destinations:
    def __init__(self, tickets: dict[str, Ticket]) -> None:
        self.tickets = tickets
        self.order: dict[str, int] = {}
        self.positions: dict[tuple[str, str], _Position] = {}
        self.item_order = count()
        self.copies = defaultdict[str, set[str]](set)
        self.at = defaultdict[_Location, dict[_Position, str]](dict)
        self.descriptions: dict[_Location, _Descriptions] = {}
        self.matches: dict[tuple[_Location, int, str], tuple[Ticket, str]] = {}
        self.near = defaultdict[_Location, list[tuple[bool, str, _Position]]](list)
        self.rooms = defaultdict[str, list[str]](list)
        self.sizes = Counter[str]()
        self.loose = Counter[str]()
        self.unsorted: set[str] = set()
        self.names: dict[tuple[str, str], str] = {}
        self.refs: dict[tuple[str, str], str] = {}
        self.used: set[str] = set()
        for ticket in tickets.values():
            self.add(ticket)

    def add(self, ticket: Ticket) -> None:
        key, project, row = ticket.key, ticket.project, ticket.row
        self.order[key] = len(self.order)
        ref, name = row.get("ref"), row.get("summary") or ""
        if ref:
            self.used.add(ref)
        if row.get("group") and _REST.match(name):
            self.unsorted.add(key)
            self.loose[project] += 1
        if ticket.shut:
            return
        self.names.setdefault((project, name.casefold()), key)
        if ref:
            self.refs.setdefault((project, ref), key)
        for one in ticket.now.values():
            self.include(ticket, one)
        if key in self.unsorted and self.sizes[key] < MOST:
            heappush(self.rooms[project], key)

    def include(self, ticket: Ticket, one: Fault) -> None:
        key = ticket.key
        position = self.positions.setdefault((key, one.id), (self.order[key], next(self.item_order), key, one.id))
        self.copies[one.id].add(key)
        if one.done:
            return
        self.matches.clear()
        self.sizes[key] += 1
        location = _location(ticket.project, one)
        self.at[location][position] = one.what
        if location in self.descriptions:
            self.descriptions[location].update(position, one.what)
        if one.place and ticket.row.get("group"):
            heappush(self.near[location], (key in self.unsorted, key, position))

    def remove(self, ticket: Ticket, one: Fault, *, moved: bool) -> None:
        key = ticket.key
        position = self.positions[key, one.id]
        if moved:
            del self.positions[key, one.id]
            self.copies[one.id].remove(key)
        if not one.done:
            self.matches.clear()
            location = _location(ticket.project, one)
            del self.at[location][position]
            if location in self.descriptions:
                self.descriptions[location].update(position, one.what, remove=True)
            self.sizes[key] -= 1
            if key in self.unsorted and self.sizes[key] == MOST - 1:
                heappush(self.rooms[ticket.project], key)

    def candidates(self, location: _Location, text: str) -> Iterable[_Position]:
        rows = self.at.get(location)
        if not rows or len(rows) == 1:
            return rows or ()
        if location not in self.descriptions:
            index = self.descriptions[location] = _Descriptions()
            for position, what in rows.items():
                index.update(position, what)
        return self.descriptions[location].candidates(text)

    def same(self, project: str, one: Fault) -> tuple[Ticket, Fault] | None:
        if not one.path:
            return None
        location = _location(project, one)
        query = location, 0 if one.place else one.line, one.what
        if match := self.matches.get(query):
            ticket, id_ = match
            return ticket, ticket.now[id_]
        bucket = location[-1]
        buckets = (bucket,) if one.place else range(bucket - 1, bucket + 2)
        groups = (self.candidates((*location[:4], n), one.what) for n in buckets)
        for _, _, key, id_ in merge(*groups):
            ticket = self.tickets[key]
            if older.same(old := ticket.now[id_], one):
                self.matches[query] = ticket, id_
                return ticket, old
        return None

    def like(self, project: str, one: Fault) -> Ticket | None:
        location = _location(project, one)
        near = self.near.get(location)
        while near:
            _, key, position = near[0]
            if position in self.at[location]:
                return self.tickets[key]
            heappop(near)
        room = self.rooms.get(project)
        while room:
            if self.sizes[room[0]] < MOST:
                return self.tickets[room[0]]
            heappop(room)
        return None


def bring(run: ticket_writer.Run, who: Mapping[str, Sequence[Address]]) -> None:
    _Board(run, who).all()


_OUTBOX: Final = "older:outbox"


def _marker(state: Path, now: float) -> str:
    with kept_messages._writing(state) as db:  # pyright: ignore[reportPrivateUsage]
        db.execute("INSERT OR IGNORE INTO kept(name, at, said) VALUES (?, ?, ?)", (_OUTBOX, now, json.dumps(uuid.uuid4().hex)))
        marker = json.loads(db.execute("SELECT said FROM kept WHERE name = ?", (_OUTBOX,)).fetchone()[0])
        if not isinstance(marker, str) or not re.fullmatch("[a-f0-9]{32}", marker):
            raise HarnessError("older_outbox")
        return marker


def _batch(row: Row, batch: str, proof: Sequence[Any]) -> str:
    return digest([batch, proof, [[key, row["pending"][key]] for key in row["sending"][batch]]])


def _receipts(state: Path, world: desk.World, row: Row, now: float) -> None:
    batches = row.get("sending")
    if not batches:
        return
    attempts = row.get("attempts", {})
    try:
        with kept_messages._reading(state) as db:  # pyright: ignore[reportPrivateUsage]
            if not db:
                return
            found = db.execute(
                """SELECT b.key, m.said, q.id, q.thread, q.how, old.id, q.machine, q.dest, q.digest, q.wrote FROM json_each(?) b
                   LEFT JOIN kept m ON m.name = ?
                   LEFT JOIN kept_out q ON q.id = b.key
                   LEFT JOIN kept_out old ON old.id = b.value ->> 2""",
                (json.dumps(attempts or dict.fromkeys(batches)), _OUTBOX),
            ).fetchall()
    except (*BROKEN, OSError, sqlite3.Error):
        return
    for batch, saved, id_, thread, how, legacy, machine, dest, content, wrote in found:
        try:
            keys = batches[batch]
            if not keys or len(set(keys)) != len(keys) or any(key not in row["had"] or key not in row["pending"] for key in keys):
                continue
            if attempts:
                marker, at, _, address, body, seal = attempts[batch]
                if (
                    not re.fullmatch("[a-f0-9]{32}", marker)
                    or saved != json.dumps(marker)
                    or not 0 < at <= now
                    or seal != _batch(row, batch, attempts[batch][:-1])
                    or (id_ and (content != body or wrote != at or (machine, dest) not in (tuple(address), threads.follow(world.moves, tuple(address)))))
                ):
                    continue
                if not id_ and not legacy and now - at < kept_messages.KEPT_S:
                    for key in keys:
                        row["permits"][key] = digest([key, row["pending"][key]])
                    del attempts[batch], batches[batch]
                    continue
            elif id_:
                if any(key in row.get("permits", {}) for key in keys):
                    continue
                tickets = {row["pending"][key][2] for key in keys}
                if len(tickets) != 1 or ticket_back.instruction_ids(f"older {tickets.pop()} {digest(sorted(keys))}", (machine, dest))[0] != batch:
                    continue
        except BROKEN:
            continue
        if id_ and thread == "" and how in (kept_messages.OPEN, kept_messages.GIVEN, kept_messages.ARRIVED, kept_messages.BACK, kept_messages.CANNOT):
            for key in keys:
                row["sent"][key] = row["pending"].pop(key)[0]
                row.get("permits", {}).pop(key, None)
            attempts.pop(batch, None)
            del batches[batch]


def _current(world: desk.World, machine: str) -> bool:
    return machine not in world.unread and 0 <= world.at - world.listed.get(machine, float("-inf")) < older.STOPS_S


def _notice(board: Row, key: str) -> Notice:
    notice = Notice(*board["pending"][key])
    if target := board.get("targets", {}).get(key):
        complete = notice._replace(ticket=target[0])
        if not notice.ticket and target[1] == digest([key, complete]):
            return complete
        return notice._replace(ticket="")
    return notice


def _grant(key: str, notice: Sequence[Any], source: str, target: str, request: str, term: str) -> str:
    return digest([key, *notice[:6], float(notice[6]), *notice[7:], source, target, request, term])


def _clear_waits(state: Path, row: Row, earlier: Row) -> None:
    saved = row.get("waiting", {})
    pending = row.get("pending", {})
    clear = set(row.pop("clearing", ()))
    clear.update(one[3] for key, one in earlier.items() if key not in pending and row["sent"].get(key) == one[0])
    if not clear:
        return
    clear.intersection_update(saved)
    clear.difference_update(one[3] for one in pending.values())
    for repo in sorted(clear):
        try:
            if who_hears.matter(state, f"faults:waiting:{repo}", "FAULTS", "", to=(desk.PART, repo) if repo else None, quiet=True):
                del saved[repo]
                continue
        except (*BROKEN, OSError, sqlite3.Error):
            pass
        row.setdefault("clearing", []).append(repo)


def handoff(state: Path, world: desk.World, row: Row, target: str, now: float) -> bool:
    if not row.get("pending") and not row.get("clearing"):
        return False
    before = digest(row)
    earlier = dict(row["pending"]) if row.get("waiting") else {}
    _receipts(state, world, row, now)
    board = world.older.get(target, {}).get("board", {})
    if target and _current(world, target) and board.get("turn", 0) > 0 and board.get("term"):
        transfer = row.setdefault("transfer", {})
        for key, notice in list(row["pending"].items()):
            if board.get("sent", {}).get(key) == notice[0]:
                row["sent"][key] = row["pending"].pop(key)[0]
                transfer.pop(key, None)
                row.get("permits", {}).pop(key, None)
                continue
            asking, request, previous = board.get("transfer", {}).get(key, ("", "", ""))
            if asking != world.here or key not in board.get("had", {}) or key not in board.get("pending", {}) or list(_notice(board, key)) != notice:
                continue
            owner, claimed, grant = transfer.get(key, ("", "", ""))
            if owner:
                if owner != target or request != claimed or not (grant or previous == _grant(key, notice, target, world.here, request, row.get("term", ""))):
                    continue
            elif row.get("permits", {}).get(key) != digest([key, notice]):
                continue
            transfer[key] = [target, request, _grant(key, notice, world.here, target, request, board["term"])]
            row.setdefault("permits", {})[key] = ""
    _clear_waits(state, row, earlier)
    return before != digest(row)


class _Update(NamedTuple):
    ticket: str
    original: str
    proof: str = ""


def _available(id_: str, removed: Collection[str]) -> str:
    return next(number for n in count() if (number := older.line_id(id_, n)) not in removed)


class _Board:
    def __init__(self, run: ticket_writer.Run, who: Mapping[str, Sequence[Address]]) -> None:
        self.run, self.state, self.now, self.who = run, run.state, run.now, who
        self.row: Row = run.kept.setdefault(FAULTS, {})
        for name in ("had", "tickets", "names", "called", "off", "bad", "ended", "named", "open", "who", "past"):
            self.row.setdefault(name, {})
        self.parts = older.parts(run.state, run.world)
        self.projects: list[str] = run.place.get("projects", [])
        self.there: dict[str, Ticket] = {}
        self._destinations: _Destinations | None = None
        self.on: dict[str, tuple[Ticket, str]] = {}
        self.new: dict[str, Fault] = {}
        self.created: dict[str, str] = {}
        self.last = digest(self.row)
        self.setups: dict[str, Row] = {}
        self.labels: dict[str, str] = {}
        self.names: Sequence[Mapping[str, str]] = ()

    def receipts(self) -> None:
        had = self.row["had"]
        world = self.run.world
        _receipts(self.state, world, self.row, self.now)
        self.pending = {key: Notice(*row) for key, row in self.row.get("pending", {}).items()}
        self.sent: dict[str, str] = self.row.setdefault("sent", {})
        self.transfer: dict[str, list[str]] = self.row.setdefault("transfer", {})
        self.permits: dict[str, str] = self.row.setdefault("permits", {})
        request = ""
        for machine, part in self.parts.items():
            board = part.get("board", {})
            if machine == world.here or not board.get("list"):
                continue
            for key, number in board.get("sent", {}).items():
                if key not in self.pending or self.pending[key].number == number:
                    self.sent[key] = number
            for key in board.get("pending", {}):
                if key not in board.get("had", {}) or key in self.sent:
                    continue
                notice = _notice(board, key)
                local = self.pending.get(key)
                if not local or (
                    not local.ticket
                    and notice.ticket
                    and key in board.get("targets", {})
                    and (not local.order or local.order == notice.order)
                    and notice._replace(ticket="", order=local.order) == local
                ):
                    request = request or uuid.uuid4().hex
                    self.pending[key] = notice
                    self.transfer[key] = [machine, request, ""]
                    self.permits[key] = ""
                    if not self.row.get("term"):
                        self.row["term"] = uuid.uuid4().hex
                elif notice.order and not local.order and notice._replace(order="") == local and key in self.transfer:
                    self.pending[key] = notice
                had.setdefault(key, board["had"][key])
                owner, claim, _ = self.transfer.get(key, ("", "", ""))
                if (
                    owner == machine
                    and notice.ticket
                    and self.pending[key] == notice
                    and board.get("turn") == 0
                    and _current(world, machine)
                    and self.row.get("term")
                    and board.get("transfer", {}).get(key) == [world.here, claim, _grant(key, notice, machine, world.here, claim, self.row["term"])]
                ):
                    del self.transfer[key]
                    self.permits[key] = digest([key, notice])
        for key in self.sent:
            self.pending.pop(key, None)
            self.transfer.pop(key, None)
            self.permits.pop(key, None)
        self.updating = {key: _Update(*row) for key, row in self.row.get("updating", {}).items() if key not in had and key not in self.sent}
        self.row["pending"] = self.pending
        self.retry = set(self.pending)

    def all(self) -> None:
        self.receipts()
        words = [(key, word) for part in self.parts.values() for key, word in older.told(part).items() if key not in self.row["had"] and key not in self.sent]
        words.sort(key=lambda one: (one[1].at, one[0]))
        self.interrupted(words)
        try:
            self.asks([word for _, word in words])
        except BROKEN:
            if self.pending and not self.row.get("waiting"):
                self.waiting()
                self.saves()
            raise
        for _ in range(TRIES):
            if self.round(words):
                break
        if any(one.now != one.was for one in self.there.values()):
            self.begins()
        self.ends()
        self.tells()
        self.row.pop("trouble", None)
        self.notes()
        self.nobody()
        self.saves()

    def asks(self, words: Sequence[Word]) -> None:
        known: Row = self.row["tickets"]
        if not 0 <= self.now - self.row.get("asked", 0) < _HOUR:
            self.row["called"] = {}
            for repo, root in self.run.repos.items():
                self.label(repo, root.name, older.project(root) or self.called(root.name))
            rows = self.lists(f"labels = {LABEL}")
            rows |= self.named(({*known} or self.finds()) - rows.keys())
            self.reads(rows)
            self.row["tickets"], self.row["asked"] = rows, self.now
        elif touched := self.run.touched & known.keys():
            self.reads(self.named(touched))
        wanted = {key for word in words for key in (word.ticket, self.piece(word)) if key}
        wanted.update(one.filed for one in self.pending.values())
        if more := {key for key in wanted - self.row["tickets"].keys() if key.rpartition("-")[0] in self.projects}:
            self.reads(self.named(more))

    def finds(self, projects: Collection[str] | None = None) -> set[str]:
        found: set[str] = set()
        for project in self.projects if projects is None else projects:
            lines = pieces._pages("delivery", "todos", "--project", project, of="todos")[0]  # pyright: ignore[reportPrivateUsage]
            found |= {one["key"] for one in lines if _TITLE.match(one["title"])}
        return found

    def lists(self, asked: str) -> dict[str, Row]:
        return {row["key"]: _header(row) for row in _issues(asked)}

    def named(self, keys: Collection[str]) -> dict[str, Row]:
        found: dict[str, Row] = {}
        for some in batched(sorted(keys), 100):
            found |= self.lists(f"key in ({', '.join(some)})")
        return found

    def reads(self, rows: Mapping[str, Row]) -> None:

        def items(key: str) -> tuple[list[Row], int]:
            for n in range(TRIES):
                try:
                    return pieces._pages("work", "list", key, of="items")  # pyright: ignore[reportPrivateUsage]
                except TicketCallError as exc:
                    if "busy" not in exc.reason or n == TRIES - 1:
                        raise
                    time.sleep(1 + n)
            raise AssertionError

        asks = [key for key, row in rows.items() if self.lines(key).get("version") != row["version"]]
        with ThreadPoolExecutor(2) as pool:
            for some in batched(asks, 10):
                for key, (its, version) in zip(some, pool.map(items, some), strict=True):
                    self.keep(key, version, its)
                self.run.save(*map(_name, some))
        self.row["tickets"] |= rows
        self.saves()

    def keep(self, key: str, version: int, items: Sequence[Row]) -> None:
        there = {one["id"] for one in items}
        self.off(key, [one["id"] for one in self.lines(key).get("items", ()) if one["id"] not in there])
        self.run.kept[_name(key)] = {
            **self.lines(key),
            "version": version,
            "items": [{name: one[name] for name in _KEEPS if one.get(name)} for one in items],
        }

    def saves(self) -> None:
        if (now := digest(self.row)) != self.last:
            self.last = now
            self.run.save(FAULTS)

    def lines(self, key: str) -> Row:
        return self.run.kept.get(_name(key), {})

    def off(self, key: str, ids: Collection[str]) -> None:
        if ids:
            self.row["off"][key] = sorted({*self.row["off"].get(key, ()), *ids})

    @property
    def destinations(self) -> _Destinations:
        if self._destinations is None:
            self._destinations = _Destinations(self.there)
        return self._destinations

    def begins(self) -> None:
        self._destinations = None
        self.there = {key: Ticket.of(key, row, self.lines(key).get("items", ()), self.row["open"]) for key, row in self.row["tickets"].items()}
        names: dict[str, list[str]] = self.row["names"]
        views = [*self.there.values(), *(one.active for one in self.there.values() if one.active)]
        used = {old.repo for one in views for old in one.now.values()}
        labels = {name: self.label(names[name][0], name) for name in used & names.keys()}
        for one in views:
            for id_, old in one.now.items():
                if (label := labels.get(old.repo, old.repo)) != old.repo:
                    one.now[id_] = old._replace(repo=label)
                    if one.shut:
                        one.was[id_] = one.was[id_]._replace(repo=label)
        lines = [(ticket, one) for ticket in self.there.values() for one in ticket.now.values()]
        lines.sort(key=lambda at: (not (at[0].shut or at[1].done), at[0].newest))
        self.on = {id_: (ticket, one.id) for ticket, one in lines for id_ in one.numbers}

    def unresolved(self, waiting: Collection[tuple[str, _Update]]) -> set[str]:
        if not waiting:
            return set()
        wanted = {number for alias, update in waiting for number in (alias, update.original) if number}
        projects = {update.ticket.rpartition("-")[0] for _, update in waiting}
        keys = {key for key in self.row["tickets"] if key.rpartition("-")[0] in projects}
        keys.update(update.ticket for _, update in waiting if not update.original)
        try:
            keys |= self.finds(projects)
            rows = self.named(keys)
            self.reads(rows)
            if rows.keys() != keys or any(self.lines(key).get("version") != row["version"] for key, row in rows.items()) or self.named(keys) != rows:
                return wanted
        except BROKEN:
            return wanted
        removed = {key: set(self.row["off"].get(key, ())) for key in {update.ticket for _, update in waiting if not update.original}}
        fresh = {_available(alias, removed[update.ticket]): alias for alias, update in waiting if not update.original}
        holders: dict[str, tuple[str, str] | None] = {}
        for key in self.row["tickets"]:
            for item in self.lines(key).get("items", ()):
                one = older.read(item) if item["kind"] == "todo" else None
                if (expected := fresh.get(item["id"])) and (not one or one.id != expected):
                    holders[expected] = None
                if one:
                    for number in one.numbers:
                        if number in wanted:
                            holders[number] = None if number in holders else (key, one.id)
        held: set[str] = set()
        for alias, update in waiting:
            if not update.original and alias not in holders:
                continue
            original = update.original or alias
            holder = holders.get(original)
            if not holder or holder != holders.get(alias) or holder[1] != original or holder[0].rpartition("-")[0] != update.ticket.rpartition("-")[0]:
                held.update((original, alias))
        return held

    def interrupted(self, words: Sequence[tuple[str, Word]]) -> None:
        if not words or not self.row["bad"]:
            return
        timeout = ticket_writer.reason(HarnessError("colophon_timeout"))
        failed = {key: row["failed"] for key, row in self.row["bad"].items() if row.get("why") == timeout and ticket_of.KEY.fullmatch(key) and "failed" in row}
        if not failed:
            return
        known = {
            number
            for ticket in self.row["tickets"]
            for item in self.lines(ticket).get("items", ())
            if item["kind"] == "todo" and (one := older.read(item))
            for number in one.numbers
        }
        projects = {key.rpartition("-")[0]: key for key in sorted(failed, key=failed.__getitem__)}
        for key, word in words:
            if key in self.updating or word.kind != FOUND or word.told or word.id in known:
                continue
            ticket = word.ticket or self.piece(word) or projects.get(self.project(word))
            if ticket and ticket in failed and word.at <= failed[ticket]:
                self.updating[key] = _Update(ticket, "")
        if self.updating:
            self.row["updating"] = self.updating
            self.saves()

    def plan(self, words: Sequence[tuple[str, Word]]) -> tuple[dict[str, set[str] | None], dict[str, list[str]]]:
        waiting = self.updating
        held = self.unresolved([(word.id, waiting[key]) for key, word in words if key in waiting])
        self.begins()
        self.new.clear()
        existing = {key: self.on[word.id] for key, word in words if word.kind == FOUND and word.id in self.on}
        for key, word in words:
            if key in existing and key in waiting and not waiting[key].original:
                ticket, id_ = existing[key]
                if older_told.corroboration(ticket.was[id_]) != older_told.corroboration(self.fault(word)):
                    held.add(word.id)
        took = {key: self.takes(key, word) for key, word in words if word.kind != FOUND or word.id not in held}
        self._destinations = None
        changes = defaultdict[str, list[str]](list)
        for key, word in words:
            if key not in self.new or self.new[key].id != word.id:
                continue
            ticket, id_ = self.on[word.id]
            if id_ == word.id and id_ not in ticket.was and not ticket.row.get("new") and took[key] == {ticket.key}:
                if key not in self.updating or self.updating[key].ticket != ticket.key:
                    self.updating[key] = _Update(ticket.key, "")
                changes[ticket.key].append(key)
        for key, (ticket, id_) in existing.items():
            if took.get(key) == {ticket.key} and id_ in ticket.now and ticket.now[id_] != ticket.was.get(id_):
                if key not in self.updating or self.updating[key].ticket != ticket.key or self.updating[key].original != id_:
                    self.updating[key] = _Update(ticket.key, id_)
                changes[ticket.key].append(key)
        if self.updating:
            self.row["updating"] = self.updating
            self.saves()
        return took, changes

    def round(self, words: Sequence[tuple[str, Word]]) -> bool:
        had: dict[str, float] = self.row["had"]
        took, changes = self.plan([(key, word) for key, word in words if key not in had])
        later: set[str] = set()
        self.mends()
        bad: set[str] = set()
        failures: dict[str, str] = {}
        conflicts: set[str] = set()
        filing = {update.ticket for key, update in self.updating.items() if not update.original and key in took}
        again = False
        away = ""
        for one in sorted(self.there.values(), key=lambda one: (bool(one.after), one.key)):
            if one.now == one.was:
                continue
            name = one.project if one.row.get("new") else one.key
            mine: Row = self.row["bad"].get(name, {})
            if away or one.after & bad or self.now < mine.get("next", 0):
                bad.add(one.key)
                continue
            try:
                if one.row.get("new"):
                    later |= {one.key} if any(its.done for its in one.now.values()) else set()
                    self.opens(one)
                    again = True
                else:
                    self.puts(one)
                self.row["bad"].pop(name, None)
            except BROKEN as exc:
                bad.add(one.key)
                why = ticket_writer.reason(exc)
                away = why if ticket_writer.unreachable(exc) else ""
                if one.row.get("new"):
                    self.run.fails(self.row["bad"].setdefault(name, {}), why)
                    continue
                failures[name] = why
                if isinstance(exc, TicketCallError) or (name in filing and isinstance(exc, HarnessError) and exc.code == "colophon_timeout"):
                    conflicts.add(name)
        changed = self.moved(conflicts)
        again |= bool(changed)
        for name in failures.keys() - changed:
            mine = self.row["bad"].setdefault(name, {})
            ticket = self.there[name]
            updates = {self.updating[key].original or self.new[key].id: self.updating[key].proof for key in changes.get(name, ())}
            intended = {id_: ticket.now[id_] for id_ in updates}
            ours = not mine or digest([mine, intended]) in updates.values()
            self.run.fails(mine, failures[name])
            if ours and updates and ticket.was | intended == ticket.now:
                proof = digest([mine, intended])
                for key in changes[name]:
                    self.updating[key] = self.updating[key]._replace(proof=proof)
        had |= {
            key: self.now
            for key, word in words
            if (its := took.get(key)) is not None and bad.isdisjoint(its) and (later.isdisjoint(its) or word.kind in (FOUND, GROUP))
        }
        separate = self.row.setdefault("separate", {})
        recovered = defaultdict[tuple[str, str], dict[str, Fault]](dict)
        for key, word in words:
            if key in had and word.kind == FOUND:
                previous = self.updating.pop(key, None)
                if previous and previous.proof and took.get(key) == {previous.ticket}:
                    id_ = previous.original or word.id
                    if confirmed := self.there[previous.ticket].was.get(id_):
                        recovered[previous.ticket, previous.proof][id_] = confirmed if previous.original else confirmed._replace(item="")
                repo = word.repo if older.separate(word) else ""
                separate[word.id] = repo if separate.get(word.id, repo) == repo else ""
                if (one := self.new.get(key)) and key not in self.sent:
                    ticket, item = self.on[one.id]
                    filed = self.created.get(ticket.key, ticket.key)
                    target = one.piece or word.ticket or (one.came if ticket_of.KEY.fullmatch(one.came) else filed)
                    self.pending[key] = Notice(
                        one.id,
                        item,
                        filed,
                        word.repo,
                        target,
                        older_told.observation(word.who, word.repo, word.base),
                        word.at,
                        one.weight,
                        digest(older_told.corroboration(one)),
                    )
                    self.permits[key] = digest([key, self.pending[key]])
        for (name, proof), confirmed in recovered.items():
            if (mine := self.row["bad"].get(name)) and proof == digest([mine, confirmed]):
                del self.row["bad"][name]
        if not self.updating:
            self.row.pop("updating", None)
        self.saves()
        return not again

    def moved(self, keys: Collection[str]) -> set[str]:
        if not keys:
            return set()
        before = {key: (self.lines(key).get("version"), self.there[key].row["category"]) for key in keys}
        try:
            rows = self.named(keys)
            self.reads(rows)
        except BROKEN:
            return set()
        gone = before.keys() - rows.keys()
        for key in gone:
            del self.row["tickets"][key]
        return gone | {key for key, row in rows.items() if (row["version"], row["category"]) != before[key]}

    def fault(self, word: Word) -> Fault:

        def clean(text: str) -> str:
            return self.run.clean({"repos": [word.repo]}, text)

        its = (word.what, word.path, word.place, word.also, word.day, word.came)
        what, path, place, also, day, came = map(clean, its)
        return Fault(
            word.id,
            word.weight,
            what,
            self.label(word.repo, word.name),
            path,
            word.line,
            place,
            also,
            day,
            came,
            self.piece(word),
            clean(word.known),
            word.base[:12],
            by=self.by(word),
        )

    def by(self, word: Word) -> str:
        hides = partial(self.run.private, {"repos": [word.repo]})
        if not hides(word.by):
            return word.by
        name, *rest = word.by.rsplit(", ", 2)
        nobody = "a reader with a private name"
        said = ", ".join([nobody if hides(name) else name, *(part for part in rest if not hides(part))])
        return nobody if hides(said) else said

    def label(self, repo: str, name: str, project: str = "") -> str:
        names: dict[str, list[str]] = self.row["names"]
        name = " ".join(re.split(r"[\s,:]+", name))
        if not repo or not name:
            return ""
        if repo not in self.labels:
            hides, private = f"a repository {repo[:6]}", partial(self.run.private, {"repos": [repo]})
            given = [label for label, (id_, _) in names.items() if id_ == repo] or [name if name not in names else f"{name} {repo[:6]}"]
            self.labels[repo] = hides if hides in given or private(given[0]) else given[0]
        label = self.labels[repo]
        names[label] = [repo, project or (names[label][1] if label in names else "")]
        return label

    def project(self, word: Word) -> str:
        if word.project in self.projects:
            return word.project
        if found := next((its[1] for its in self.row["names"].values() if its[0] == word.repo), ""):
            return found
        return self.called(word.project)

    def called(self, name: str) -> str:
        known: dict[str, str] = self.row["called"]
        if name and name not in known:
            self.names = self.names or colophon_tickets.list_projects()
            known[name] = colophon_tickets.project_named([name], self.names)
        return known.get(name, "")

    def piece(self, word: Word) -> str:
        if word.piece.isdigit() and (project := self.project(word)):
            return f"{project}-{word.piece}"
        return word.piece if ticket_of.KEY.fullmatch(word.piece) else ""

    def takes(self, key: str, word: Word) -> set[str] | None:
        if word.kind == FOUND:
            return self.found(key, word)
        if word.kind not in (NO, GROUP):
            return None
        if word.id not in self.on:
            return set() if self.now - word.at > _DAY else None
        ticket, id_ = self.on[word.id]
        old = ticket.now[id_]
        if ticket.shut or old.done:
            return set()
        if word.kind == NO:
            if self._destinations:
                self._destinations.remove(ticket, old, moved=False)
            ticket.now[id_] = old._replace(done=True, how=NONE, of=self.fault(word).what)
            return {ticket.key}
        to = self.group(ticket.project, word.group, word.cause) if word.group else self.there.get(word.ticket)
        if not to or to.shut:
            return set()
        places = self.destinations
        if id_ not in to.now or to.now[id_].done:
            to.now[id_] = old._replace(item="")
            places.include(to, to.now[id_])
        its = [self.there[key] for key in places.copies[id_] if key != to.key]
        for one in its:
            places.remove(one, one.now.pop(id_), moved=True)
            one.after.add(to.key)
        self.on |= dict.fromkeys(old.numbers, (to, id_))
        return {to.key, *(one.key for one in its)}

    def found(self, key: str, word: Word) -> set[str] | None:
        if not (project := self.project(word)):
            return None
        one = self.fault(word)
        for n in count():
            one = one._replace(id=digest([word.id, n])[:8] if n else word.id)
            if one.id not in self.on:
                break
            ticket, id_ = self.on[one.id]
            old = ticket.now[id_]
            if ticket.project != project and (not old.repo or old.repo != one.repo):
                continue
            if not old.done and not ticket.shut:
                return self.again(ticket, old, one, key if not word.told else "")
            if old.how == LIVE:
                older.observe(self.row.setdefault("unverified", {}), word, ticket.key)
                if not word.verified:
                    return None if word.base else set()
            if old.how == NONE or one.base in ("", old.base):
                return set()
        if same := self.destinations.same(project, one):
            return self.again(*same, one, key if not word.told else "")
        ticket = self.there.get(word.ticket) or self.there.get(one.piece)
        if not ticket or ticket.shut:
            ticket = self.group(project, word.group, word.cause) if word.group else self.like(project, one)
        ticket.now[one.id] = one
        self.destinations.include(ticket, one)
        self.on[one.id] = ticket, one.id
        if not word.told:
            self.new[key] = one
        return {ticket.key}

    def again(self, ticket: Ticket, old: Fault, one: Fault, source: str) -> set[str]:
        if source:
            self.new[source] = one
            note = older_told.corroboration(one)
            if note != older_told.corroboration(old._replace(weight=one.weight)) and note not in old.more.splitlines():
                old = old._replace(more="\n".join(filter(None, (old.more, note))))
        ids = ", ".join(dict.fromkeys((*old.numbers[1:], *({one.id} - {old.id}))))
        ticket.now[old.id] = old._replace(ids=ids, weight=min(old.weight, one.weight, key=WEIGHTS.index))
        self.on[one.id] = ticket, old.id
        return {ticket.key}

    def like(self, project: str, one: Fault) -> Ticket:
        if ticket := self.destinations.like(project, one):
            return ticket
        rest = self.destinations.loose[project]
        return self.group(project, f"{REST}, part {rest + 1}" if rest else REST, "")

    def group(self, project: str, name: str, cause: str) -> Ticket:
        places = self.destinations
        name = older.cut(name, 200)
        folded = name.casefold()
        for n in count():
            ref = older.line_id(f"{project}\n{folded}", n)
            keys = places.names.get((project, folded)), places.refs.get((project, ref))
            if match := min((key for key in keys if key), key=places.order.__getitem__, default=None):
                return self.there[match]
            if ref not in places.used:
                row = {"new": True, "project": project, "summary": name, "cause": cause, "ref": ref, "group": True, "category": "todo"}
                self.there[ref] = Ticket(ref, row, {}, {}, {})
                places.add(self.there[ref])
                return self.there[ref]
        raise AssertionError

    def mends(self) -> None:
        live: Row = {id_: commit[:12] for part in reversed(self.parts.values()) for id_, commit in part.get("live", {}).items()}
        for ticket in self.there.values():
            for one in () if ticket.shut else ticket.open():
                commit = next((live[id_] for id_ in one.numbers if id_ in live), one.of)
                if commit != one.of:
                    ticket.now[one.id] = one._replace(done=True, how=LIVE, of=commit)

    def ops(self, one: Ticket) -> list[Row]:
        found: list[Row] = []
        off = set(self.row["off"].get(one.key, ()))
        for id_, new in one.now.items():
            old = one.was.get(id_)
            if new == old:
                continue
            title, note = older.said(new)
            row = {"title": title, "note": note, "state": "done" if new.done else "open"}
            number = new.item or _available(id_, off)
            item = one.items.get(number, {})
            if differs := {name: value for name, value in row.items() if item.get(name) != value}:
                found.append({"id": number, "kind": "todo", **differs})
        gone = (old for id_, old in one.was.items() if id_ not in one.now)
        return [*found, *({"id": old.item or older.line_id(old.id), "remove": True} for old in gone)]

    def puts(self, one: Ticket) -> None:
        mine = self.lines(one.key)
        for ops in batched(self.ops(one), 50):
            fresh = [op["id"] for op in ops if "title" in op and op["id"] not in one.items]
            try:
                row = self.call(["work", "update", one.key, "--if-version", str(mine["version"]), "--file", "-"], ops)
            except TicketCallError as exc:
                if _GONE in exc.reason:
                    self.off(one.key, fresh)
                raise
            items = {**one.items}
            for op in ops:
                items[op["id"]] = {**items.get(op["id"], {}), **op}
            one.items = {id_: item for id_, item in items.items() if "remove" not in item}
            self.off(one.key, [op["id"] for op in ops if "remove" in op])
            mine |= {"version": int(row.get("issue_version") or row["version"]), "items": [*one.items.values()]}
            self.row["tickets"][one.key]["version"] = mine["version"]
            self.run.save(FAULTS, _name(one.key))
        self.run.wrote[one.key] = f"{self.run.wrote.get(one.key, '')} faults".strip()

    def call(self, args: Sequence[str], said: object = None) -> Row:
        return colophon_tickets.call(args, stdin="" if said is None else json.dumps(said))

    def opens(self, one: Ticket) -> None:
        kind, assignee, parent = self.kind(one.project)
        cause = self.run.clean({}, one.row["cause"])
        first = _LOOSE if _REST.match(one.row["summary"]) else cause and f"What they have in common, and what is repaired once: {cause}"
        one.now = {id_: its._replace(done=False, how="", of="") if its.done else its for id_, its in one.now.items()}
        lines = self.ops(one)
        asks = {"id": str(uuid.uuid4()), "kind": "criterion", "title": _OUTCOME, "proof_required": False, "human_required": False}
        self.created[one.key] = self.make(
            one.row["ref"],
            [
                "--project",
                one.project,
                "--type",
                kind,
                f"--summary={self.run.clean({}, one.row['summary'])}",
                f"--description={f'{first}\n\n' * bool(first)}{_ABOUT}",
                f"--labels={LABEL}",
                *([f"--parent={parent}"] if parent else []),
                *["--assignee", "me"] * assignee,
                "--work-file",
                "-",
            ],
            [*lines, asks],
        )

    def make(self, ref: str, args: Sequence[str], said: object = None) -> str:
        try:
            row = self.call(["issue", "create", *args, "--client-ref", ref, "--json"], said)
        except TicketCallError:
            try:
                row = self.call(["issue", "view", f"ref:{ref}", "--json"])
            except TicketCallError:
                row = {}
            if not row:
                raise
        self.reads(self.named([row["key"]]))
        return row["key"]

    def kind(self, project: str) -> tuple[str, bool, str]:
        if project not in self.setups:
            self.setups[project] = self.call(["project", "export", project])
        needs = colophon_tickets.parse_project_requirements(self.setups[project])

        def fits(above: bool) -> list[tuple[bool, bool, int, str, bool]]:
            its = [
                (n, one, {*(needs.missing(colophon_tickets.CreateFields(issue_type=one.id, labels=(LABEL,)), has_description=True) or ())})
                for n, one in enumerate(needs.types)
                if not one.subtask and (one.level > 0) == above
            ]
            return sorted(
                ("parent" in lacks, one.name.casefold() != "bug", n, one.id, "assignee" in lacks) for n, one, lacks in its if lacks <= {"assignee", "parent"}
            )

        if not (its := fits(False)):
            raise pieces.No("older_no_type", f"{project} has no type of ticket that can be opened without fields of its own.")
        below, _, _, type_, assignee = its[0]
        if not below:
            return type_, assignee, ""
        parent = next((one.row["parent"] for one in self.there.values() if one.project == project and one.row["group"] and one.row.get("parent")), "")
        if not parent:
            _, _, _, above, me = fits(True)[0]
            parent = self.make(
                older.line_id(f"subject:{project}"),
                ["--project", project, "--type", above, f"--summary={_SUBJECT}", f"--description={_LOOSE}", *["--assignee", "me"] * me],
            )
        return type_, assignee, parent

    def ends(self) -> None:
        for one in self.there.values():
            lines = [item for item in one.items.values() if item["kind"] == "todo"]
            asks = [item for item in one.items.values() if item["kind"] == "criterion" and item["state"] != "met"]
            if not one.row["group"] or one.shut or not one.now or one.key in self.row["bad"] or any(item["state"] != "done" for item in lines):
                continue
            if self.row["ended"].get(one.key) == len(lines) or any(
                item["state"] == "failed" or item.get("human_required") or (item.get("proof_required") and not item.get("evidence")) for item in asks
            ):
                continue
            none = sum(old.how == NONE for old in one.now.values())
            why = f"Its {len(one.now)} faults are gone{f', and {none} of them never was one' * bool(none)}." if len(one.now) > 1 else "Its one fault is gone."
            note = f"{why} The repairs came live with other pieces, and each of those has a reading of its own."
            try:
                there = ticket_writer.There(one.key)
                want = ticket_shows.Want(ticket_shows.LIVE, self.now, {}, [], None, why)
                mine: Row = self.run.kept.setdefault(one.key, {})
                if asks:
                    self.run.sends(
                        one.key,
                        mine,
                        {},
                        ["work", "update", one.key, "--file", "-"],
                        there,
                        [{"id": item["id"], "state": "met", "note": note} for item in asks],
                    )
                if step := ticket_writer.target(there.row, ticket_shows.LIVE, True):
                    self.run.moves(one.key, mine, want, there, step)
                self.row["ended"][one.key] = len(lines)
                self.reads(self.named([one.key]))
            except BROKEN as exc:
                self.run.fails(self.row["bad"].setdefault(one.key, {}), ticket_writer.reason(exc))

    def holders(self, project: str, wanted: set[str]) -> dict[tuple[str, str], str | None]:
        known = {
            key for key, ticket in self.there.items() if ticket.project == project and any(not wanted.isdisjoint(one.numbers) for one in ticket.now.values())
        }
        progress: dict[str, Row] = self.row.setdefault("coverage", {}).setdefault(project, {})
        observed = known | {key for key, scan in progress.items() if not wanted.isdisjoint(scan.get("numbers", ()))}
        issues = _coverage(project, observed)
        todos = _todos(project, issues)
        todo = deque[str]()
        for key in progress.keys() - issues.keys():
            del progress[key]
        for key, issue in issues.items():
            if not todos[key] and key not in known:
                progress.pop(key, None)
                continue
            stamp = digest([issue["version"], issue["category"], issue["total"], todos[key]])
            scan = progress.setdefault(key, {})
            if scan.get("stamp") != stamp:
                scan = progress[key] = {"stamp": stamp}
            if "numbers" in scan:
                if key not in known and wanted.isdisjoint(scan["numbers"]):
                    continue
                if "items" in scan or (self.lines(key).get("version") == issue["version"] and scan.get("saved") == digest(self.lines(key)["items"])):
                    continue
                progress[key] = {"stamp": stamp}
            todo.append(key)
        for _ in range(_WORK_PAGES):
            if not todo:
                break
            key = todo.popleft()
            scan = progress[key]
            try:
                _work_page(key, issues[key], todos[key], scan)
            except BROKEN:
                del progress[key]
                raise
            if "numbers" not in scan:
                todo.append(key)
            elif key not in known and wanted.isdisjoint(scan["numbers"]):
                del scan["items"]
        if todo or _coverage(project, observed) != issues:
            return {}
        found: dict[str, str] = {}
        for key, scan in progress.items():
            for number in scan["numbers"]:
                found[number] = "" if number in found else key
        needed = known | {found[number] for number in wanted & found.keys() if found[number]}
        fresh: list[str] = []
        for key, scan in progress.items():
            if key not in needed:
                continue
            if "items" in scan:
                if len(fresh) == _WORK_PAGES:
                    break
                self.keep(key, issues[key]["version"], scan.pop("items"))
                scan["saved"] = digest(self.lines(key)["items"])
                fresh.append(_name(key))
            self.row["tickets"][key] = {name: value for name, value in issues[key].items() if name not in ("open", "total")}
        if fresh:
            self.run.save(*fresh)
        if any("items" in progress[key] for key in needed & progress.keys()):
            return {}
        copies = Counter(id_ for active in todos.values() for id_ in active)
        matches: dict[tuple[str, str], str | None] = {}
        for key in needed:
            for row in self.lines(key)["items"]:
                if row["kind"] != "todo" or not (one := older.read(row)):
                    continue
                numbers = one.numbers
                if one.done:
                    if copies[one.item] or not found.keys().isdisjoint(numbers):
                        continue
                elif copies[one.item] != 1 or any(found.get(number) != key for number in numbers):
                    continue
                for number in wanted.intersection(numbers):
                    matches[number, one.id] = None if one.done else key
        return matches

    def recheck(self, recipients: Mapping[str, Address]) -> dict[tuple[str, str, str], str | None]:
        wanted = defaultdict[str, set[str]](set)
        for key, notice in self.pending.items():
            if key not in recipients and not ((match := self.on.get(notice.number)) and match[0].now[match[1]].done):
                continue
            project = notice.filed.rpartition("-")[0]
            if project in self.projects and key in self.row["had"]:
                wanted[project].update((notice.number, notice.item))
        found: dict[tuple[str, str, str], str | None] = {}
        for project, numbers in wanted.items():
            try:
                found.update({(project, number, item): key for (number, item), key in self.holders(project, numbers).items()})
            except BROKEN:
                continue
        if wanted:
            self.begins()
        return found

    def tells(self) -> None:
        if not self.pending and not self.row.get("waiting"):
            return
        blocked = set(self.transfer)
        blocked.update(key for key, notice in self.pending.items() if not notice.ticket or (key in self.permits and self.permits[key] != digest([key, notice])))
        available = {key: notice for key, notice in self.pending.items() if key not in blocked}
        recipients = older_told.writers(self.state, self.run.world, available, self.who) if available else {}
        for key, notice in available.items():
            if notice != self.pending[key]:
                if self.permits.get(key) == digest([key, self.pending[key]]):
                    self.permits[key] = digest([key, notice])
                self.pending[key] = notice
        self.queued(recipients)
        self.saves()
        by = defaultdict[tuple[str, Address], dict[str, Fault]](dict)
        recovering = {
            key: notice
            for key, notice in self.pending.items()
            if key in recipients and key in self.row["had"] and notice.number == notice.item and notice.filed in self.row["bad"]
        }
        confirmed = self.recheck(recipients)
        notes: dict[tuple[str, str], dict[str, str]] = {}
        for key, notice in list(self.pending.items()):
            identity = notice.filed.rpartition("-")[0], notice.number, notice.item
            if key in blocked or key not in self.row["had"] or identity not in confirmed:
                continue
            name = confirmed[identity]
            if name is None:
                del self.pending[key]
                self.permits.pop(key, None)
                continue
            ticket, item = self.there[name].active or self.there[name], notice.item
            one = ticket.now.get(item)
            if not one or ticket.shut or one.done:
                continue
            writer = recipients.get(key)
            if (
                not writer
                or (ticket.key in self.row["bad"] and (key not in recovering or ticket.key != notice.filed))
                or ticket.project != notice.ticket.rpartition("-")[0]
                or WEIGHTS.index(one.weight) > WEIGHTS.index(notice.weight)
            ):
                continue
            if key in recovering and digest(older_told.corroboration(ticket.was[item])) != notice.evidence:
                continue
            if digest(older_told.corroboration(one._replace(weight=notice.weight))) != notice.evidence:
                if (ticket.key, item) not in notes:
                    notes[ticket.key, item] = {digest(row): row for row in one.more.splitlines()}
                note = notes[ticket.key, item].get(notice.evidence)
                if not note:
                    continue
                one = Fault(notice.number, notice.weight, note, piece=notice.ticket)
            by[ticket.key, writer][key] = one
        batches: dict[str, tuple[Address, dict[str, Fault], str, str]] = {}
        if by:
            try:
                marker = _marker(self.state, self.now)
            except (*BROKEN, OSError, sqlite3.Error):
                self.waiting()
                return
            for (ticket_key, writer), group in by.items():
                what = f"{ticket_key} {digest(sorted(group))}"
                its = list(group.values())
                text = older_told.given(ticket_key, its, any(one.piece for one in its))
                batch, short = ticket_back.instruction_ids(f"older {what}", writer)
                batches[batch] = writer, group, what, text
                self.row.setdefault("sending", {})[batch] = list(group)
                proof = [marker, self.now, short, writer, kept_messages._digest(text)]  # pyright: ignore[reportPrivateUsage]
                self.row.setdefault("attempts", {})[batch] = [*proof, _batch(self.row, batch, proof)]
                for key in group:
                    self.permits[key] = ""
            self.saves()
        for batch, (writer, group, what, text) in batches.items():
            if older_told.sends(self.state, self.run.world, writer, what, text, self.now):
                del self.row["attempts"][batch], self.row["sending"][batch]
                for key in group:
                    self.sent[key] = self.pending.pop(key).number
                    self.permits.pop(key, None)
        if not self.pending:
            self.row.pop("sending", None)
            self.row.pop("attempts", None)
        self.saves()
        self.waiting()

    def queued(self, recipients: dict[str, Address]) -> None:
        if "attempts" in self.row or any(key not in self.transfer and not permit for key, permit in self.permits.items()):
            return
        batches: dict[str, list[str]] = self.row.get("sending", {})
        if not batches:
            earlier = defaultdict[tuple[str, Address], list[str]](list)
            for key in self.retry & recipients.keys() - self.permits.keys():
                earlier[self.pending[key].filed, recipients[key]].append(key)
            for (filed, writer), keys in earlier.items():
                batches[ticket_back.instruction_ids(f"older {filed} {digest(sorted(keys))}", writer)[0]] = keys
        for id_ in ticket_back._how(self.state, batches):  # pyright: ignore[reportPrivateUsage]
            for key in batches[id_]:
                if key in self.pending:
                    self.sent[key] = self.pending.pop(key).number
                    recipients.pop(key, None)
        self.row.pop("sending", None)

    def waiting(self) -> None:
        saved: dict[str, str] = self.row.setdefault("waiting", {})
        by = defaultdict[str, list[str]](list)
        for notice in self.pending.values():
            match = self.on.get(notice.number)
            key = match[0].key if match else notice.filed
            by[notice.repo].append(f"{key} {notice.number}")
        for repo in saved.keys() | by.keys():
            its = sorted(by[repo])
            why = ""
            if its:
                why = (
                    f"{len(its)} filed reports await delivery. {', '.join(its[:3])}. "
                    "Check `harness older KEY` and the current hand-in. Correct the ticket with `harness older group ID --to KEY` or give the report to its writer."
                )
            if saved.get(repo) == why:
                continue
            if who_hears.matter(self.state, f"faults:waiting:{repo}", "FAULTS", why, to=(desk.PART, repo) if repo else None, quiet=repo in saved):
                if why:
                    saved[repo] = why
                else:
                    saved.pop(repo, None)

    def nobody(self) -> None:
        late = defaultdict[str, dict[str, str]](dict)
        open_ = (older.Open(id_, *said) for id_, said in self.row["open"].items())
        graves = older.alone(open_, self.row["who"].keys())
        for key, grave in graves.items():
            late[self.there[key].project][key] = older.many(grave)
        named: Row = self.row["named"]
        for project in {*late, *named}:
            its, was = late.get(project, {}), named.get(project, {"at": {}, "text": ""})
            why = _idle_tickets(its)
            if its and why == was["text"]:
                continue
            repos = sorted({repo for repo, name in self.row["names"].values() if name == project})
            folder = next((self.run.repos[repo] for repo in repos if repo in self.run.repos), None)
            led = {repo: lead for repo in repos if (lead := who_hears.whose(self.run.world, (desk.PART, repo)))[0] != desk.PART}
            most = Counter(lead for key in its for lead in {led.get(one.repo) for one in graves[key]})
            to = (desk.PART, max(led, key=lambda repo: most[led[repo]])) if led else None
            at = {key: self.now if key in its else when for key, when in was["at"].items() if key in its or self.now - when < _DAY}
            news = its.keys() - at.keys()
            if who_hears.matter(self.state, f"faults:{project}", f"FAULTS {project}", why, folder=folder, to=to, quiet=not news):
                named[project] = {"at": at | dict.fromkeys(news, self.now), "text": why}
            if not its:
                del named[project]

    def notes(self) -> None:
        out = {key for part in self.parts.values() for key in part.get("out", {})}
        row = self.row
        row["had"] = {key: at for key, at in row["had"].items() if key in out or key in self.pending or self.now - at < _DAY}
        row["had"] |= dict.fromkeys(out & self.sent.keys() - row["had"].keys(), self.now)
        for word in (word for part in self.parts.values() for word in older.told(part).values()):
            if word.name and word.repo:
                self.label(word.repo, word.name, self.project(word))
        open_ = [(ticket, one) for ticket in self.there.values() if not ticket.shut for one in (ticket.active or ticket).open()]
        row["past"] = self.over()
        row["open"] = {
            one.id: [one.weight, older.cut(one.what, 120), row["names"].get(one.repo, ("",))[0], one.path, one.line, one.place, ticket.key, "", one.ids]
            for ticket, one in open_
        }
        row["who"] = {key: [*who[-1]] for key in {ticket.key for ticket, _ in open_} if (who := self.who.get(key))}
        current = {number for _, one in open_ for number in one.numbers}
        row["sent"] = {key: number for key, number in self.sent.items() if key in row["had"] or number in current}
        row["separate"] = {number: repo for number, repo in row.get("separate", {}).items() if number in current}
        for _, one in open_:
            if (repo := row["names"].get(one.repo, ("",))[0]) and older.separate(one._replace(repo=repo)):
                row["separate"].setdefault(one.id, repo)
        alone: Collection[str] = self.run.place.get("alone", ())
        for key, who in row["who"].items():
            if key.rpartition("-")[0] in alone and self.row["tickets"][key]["group"]:
                self.holds(key, (who[0], who[1]))

    def over(self) -> Row:
        told = {id_: n for n, id_ in enumerate([*self.row["open"], *self.row.get("order", ())])}
        by = defaultdict[str, Row](dict)
        for ticket in sorted(self.there.values(), key=lambda one: one.newest, reverse=True):
            for one in ticket.now.values():
                if one.done:
                    by[ticket.project].setdefault(one.id, [ticket.key, one.how, older.cut(one.of, 120), one.ids])
        turns = [sorted(its.items(), key=lambda one: told.get(one[0], len(told))) for its in by.values()]
        in_turn = (one for each in zip_longest(*turns) for one in each if one)
        past = dict(islice(in_turn, older.MOST_PAST))
        self.row["order"] = [*past]
        return past

    def holds(self, key: str, who: Address) -> None:
        talk = self.run.talk(who)
        mine = self.lines(key)
        if not talk or mine.get("worker") == talk:
            return
        try:
            there = ticket_writer.There(key)
            if ticket_marks.holder(there.row) != talk:
                want = ticket_shows.Want("", self.now, {}, [], who, "", desk.unit_of(self.run.world.titles.get(who, ("",))[0]))
                self.run.worker(key, self.run.kept.setdefault(key, {}), want, there)
            mine["worker"] = talk
            self.run.save(_name(key))
        except BROKEN:
            return


def _idle_tickets(its: Mapping[str, str]) -> str:
    if not its:
        return ""
    head = (
        f"Grave faults on {len(its)} idle ticket{'s' if len(its) > 1 else ''} (`harness older`). Send each to its captain. If none, assign a visible one first."
    )
    first = sorted(its, key=lambda key: ("CRITICAL" not in its[key], key))
    shown = [f"{key} {its[key]}" for key in first[:8]]
    while shown:
        more = len(its) - len(shown)
        text = f"{head} {'; '.join(shown)}" + (f" and {more} more" if more else "")
        if len(text) <= desk.LETTERS:
            return text
        shown.pop()
    return head


def _name(key: str) -> str:
    return f"{FAULTS} {key}"
