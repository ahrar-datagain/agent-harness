"""Older faults on the board: one ticket for each group, its faults as lines, and a line is ticked once its repair is live.

`look` compares each group with what was written last, and starts a process of its own if one differs. One machine writes the
tickets of all groups: one that has the list of private names, for a reader's sentence can have the name of a client in it at any
time. The others hear from it what there is to say of a ticket. Of a ticket only what the program has written itself is its own: a word, a day, a tick or a step that
somebody else has set stays. What they have changed is known by comparing, so what was written last is kept, and what is about to
be written is noted before it goes out."""

import json
import os
import time
import uuid
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    colophon_tickets,
    desk,
    files,
    leak,
    migration_view,
    neighbours_list,
    neighbours_meet,
    older,
    paths,
    pieces,
    readings,
    threads,
    ticket_marks,
    who_hears,
    words,
    work,
)
from harness_core.colophon_tickets import TicketCallError
from harness_core.errors import HarnessError
from harness_core.leak.review import WorkspaceScan
from harness_core.older import CLOSED, MENDED, NOT, Fault, Group
from harness_core.pieces import _pages  # pyright: ignore[reportPrivateUsage]
from harness_core.threads import Address

type Row = dict[str, Any]

LEAST_S: Final = 300
"""So often at most a run starts. What changes meanwhile goes along with the next one."""
WHOLE_S: Final = 240
LONGEST_S: Final = 3600
"""So long at most until the next try, and after so long whoever leads the harness hears that nothing arrives."""
_DAY: Final = 86_400
_LETTERS: Final = 255
_LARGEST: Final = 100_000
"""A text goes out as one argument of a program, and Linux takes no more than 128 KB for one."""
SUBJECT: Final = "Older faults, not looked through yet"
_WEIGHTS: Final = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
_BAND: Final = 5 * 10**8
"""So far apart in the list are two weights. Within one the faults stand in the order in which they came."""
_OUTCOME: Final = "Every line is ticked, each because its repair is live or because it was no fault."  # fmt: skip
"""Colophon calls a ticket without an outcome unfinished, and closes none as done."""
_TICKED: Final = (
    "The program has ticked this because every line of the ticket is through."
)
_THROUGH: Final = (CLOSED, NOT)
_OFF: Final = "off"
_FIELDS: Final = {"summary": "title", "description": "text", "due": "day", "worker": "agent", "parent": "subject"}  # fmt: skip
_LINE: Final = ("title", "note", "state", "position", "conversation", "due")
_PART: Final = "older_board"
# What a ticket says depends on these alone. A change of anything else is no reason to write.
_OF_GROUP: Final = ("name", "cause", "rest", "lead", "who", "due", "under")
_OF_FAULT: Final = ("id", "weight", "path", "line", "place", "also", "repair", "what", "day", "came", "gone", "state", "who", "due", "why", "commit", "source", "reader")  # fmt: skip


class Want(NamedTuple):
    """What should stand there. A field of the ticket by its name, a field of a line as `ID.name`."""

    fields: Row
    lines: list[Fault]
    # Those that belong to another group now, or weigh less.
    left: set[str]
    held: dict[str, str]


def store(state: Path) -> Path:
    return older.store(state).with_name("board.sqlite3")


def _kept(state: Path) -> Row:
    with migration_view.opened(store(state), 0.25) as db:
        rows = db.execute("SELECT name, said FROM kept").fetchall() if db else []
    return {name: json.loads(said) for name, said in rows}


def _has_list() -> bool:
    """Whether this machine can say which names may not go out."""
    with suppress(HarnessError, OSError):
        private = leak.Denylist.load_optional(paths.resolve().leak_denylist)
        return private is not None and bool(private.literals() or private.regexes())
    return False


def _project(at: Path) -> str:
    """The project that somebody has said for this repository: in its settings, or once by a command."""
    with suppress(HarnessError, OSError):
        return colophon_tickets.discover_project(at, saved=work.saved_project(paths.resolve(), at))[0]  # fmt: skip
    return ""


def everywhere(state: Path) -> Row:
    """What this machine tells the others: the projects of the repositories that it has, and if it has the list, what there is to
    say of the tickets."""
    faulty = {fault["repo"][1] for fault in older.local(state).get("faults", {}).values() if "repo" in fault}  # fmt: skip
    # harness: allow-loop-io once for each repository with older faults, and it reads two small files
    named = {repo: key for repo, at in older.repositories(state).items() if repo in faulty and (key := _project(at))}  # fmt: skip
    where: Row = {"projects": named} if named else {}
    if not _has_list():
        return where
    found: dict[str, str] = {}
    for name, one in _kept(state).items():
        if older.ID.fullmatch(name):
            found |= {key: text for key, text in {name: one.get("says"), **one.get("held", {})}.items() if text}  # fmt: skip
    return {**where, "list": True, "said": found}


def _boards(state: Path, world: desk.World) -> dict[str, Row]:
    """What each machine with the list says, the one first that writes."""
    others = {name: part.get("board", {}) for name, part in world.older.items() if name != world.here}  # fmt: skip
    found = {**others, world.here: everywhere(state)}
    return {name: found[name] for name in sorted(found) if found[name].get("list")}


def _writes(state: Path, world: desk.World) -> bool:
    return next(iter(_boards(state, world)), "") == world.here != ""


def said(state: Path, world: desk.World | None = None) -> dict[str, str]:
    """What the list has to say of a group or a fault, by its ID, in one sentence. Under "" stands what is for the whole list."""
    world = world or desk.world(state, threads.machine())
    for name, board in _boards(state, world).items():
        found: dict[str, str] = board.get("said", {})
        heard = world.listed.get(name, 0.0)
        if name != world.here and world.at - heard > LONGEST_S:
            # Nobody writes in its place: what it has written stands only there.
            found = found | {"": f"The machine that writes these tickets was last heard at {_clock(heard)}. They wait for it."}  # fmt: skip
        return found
    return {"": "Nobody writes the tickets of these groups: no machine that this one has heard from has the list of private names."}  # fmt: skip


def _mine(state: Path, world: desk.World, now: float) -> dict[str, tuple[Group, list[Fault], str]]:  # fmt: skip
    """Each group with its lines, the heaviest first, and a short mark of all that its ticket says."""
    by: defaultdict[str, list[Fault]] = defaultdict(list)
    for one in older.known(state, world, now).values():
        if one.group and one.state != older.LIES:
            by[one.group].append(one)
    found: dict[str, tuple[Group, list[Fault], str]] = {}
    for id_, group in older.groups(state, world, now).items():
        lines = sorted(by[id_], key=lambda one: (_WEIGHTS.index(one.weight), one.at, one.id))  # fmt: skip
        whole = [[getattr(group, name) for name in _OF_GROUP]]
        whole += [[getattr(one, name) for name in _OF_FAULT] for one in lines]
        found[id_] = group, lines, neighbours_list.digest(whole)
    return found


def _due(state: Path, mine: Mapping[str, tuple[Group, list[Fault], str]], now: float) -> list[str]:  # fmt: skip
    """The groups that differ from what was written, a CRITICAL one first. One that has nothing open and never had a ticket gets
    none."""
    with migration_view.opened(store(state), 0.25) as db:
        ask = "SELECT name, said ->> 'key', said ->> 'mark', coalesce(said ->> 'next', 0), said ->> 'again' FROM kept"  # fmt: skip
        rows = db.execute(ask).fetchall() if db else []
    kept: dict[str, tuple[str, str, float, float | None]] = {one[0]: tuple(one[1:]) for one in rows}  # fmt: skip
    found: list[tuple[bool, str]] = []
    for id_, (group, lines, mark) in mine.items():
        key, last, next_, again = kept.get(id_, ("", "", 0, None))
        open_ = [one.weight for one in lines if one.state not in _THROUGH]
        new = mark != last or group.ticket != (key or "") or (again and now >= again)
        if (key or group.ticket or open_) and new and now >= next_:
            found.append((_WEIGHTS[0] not in open_, id_))
    return [id_ for _, id_ in sorted(found)]


def look(state: Path, world: desk.World, now: float) -> None:
    """Costs two reads if nothing has changed, and never asks Colophon."""
    mine = _mine(state, world, now)
    if not mine or not _writes(state, world) or not _due(state, mine, now):
        return
    begun = store(state).with_suffix(".begun")
    files.ensure_private_dir(begun.parent, base=state)
    if begun.exists() and 0 <= now - begun.stat().st_mtime < LEAST_S:
        return
    begun.touch(0o600)
    migration_view.away("from harness_core.older_board import reader; reader()")


def reader() -> None:
    """The process of its own. Of several only one does it."""
    neighbours_meet.quietly(WHOLE_S)
    config = paths.resolve()
    os.environ["PATH"] = f"{config.home / '.local/bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}"  # fmt: skip
    bring(config, time.time())


def bring(config: paths.HarnessPaths, now: float, only: Collection[str] = ()) -> None:
    """Bring the tickets up to date, or only those of these groups. Where another machine writes them, nothing happens."""
    # The conversation and the agent of whoever has started it aren't those of these tickets.
    for name in ("COLOPHON_CONVERSATION", "COLOPHON_AGENT"):
        os.environ.pop(name, None)
    state = config.state
    files.ensure_private_dir(store(state).parent, base=state)
    try:
        with files.exclusive_lock(store(state).with_suffix(".lock"), timeout_s=0):
            _Run(config, now).all(only)
    except HarnessError as exc:
        if exc.code != "state_lock_busy":
            raise


# ---- What should stand there --------------------------------------------------------------------------------------------


def _moment(at: float) -> str:
    """As Colophon writes it, so that both can be compared as they stand."""
    return datetime.fromtimestamp(int(at), UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _clock(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).astimezone(words.zone()).strftime("%d %b, %H:%M")  # fmt: skip


def _cut(text: str, most: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= most else text[: most - 1].rsplit(" ", 1)[0] + "…"


def _talk(who: Address | None) -> Row | None:
    """The thread as Colophon takes it. The number of a child of T3 has letters that it refuses."""
    named = {"kind": "t3", "environment_id": who[0], "thread_id": who[1]} if who else {}
    return named if named and colophon_tickets.takes_conversation(named) else None


def _id(key: str, many: int = 0) -> str:
    """The same fault is always the same line. Colophon never takes the ID of a removed one again."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"harness older\n{key}" + f"\n{many}" * bool(many)))  # fmt: skip


def _flat(lines: Sequence[Row], ids: Mapping[str, str]) -> Row:
    return {f"{ids[one['id']]}.{name}": one.get(name) for one in lines if one["id"] in ids for name in _LINE}  # fmt: skip


def _begun(there: Mapping[str, Any]) -> set[str]:
    """The faults that have a line in this."""
    return {key[:8] for key in there if key.endswith(".title")}


class _Stays(Exception):
    """Why a ticket stays where it is although it should move."""


class _Deleted(Exception):
    """Somebody has deleted the ticket."""


class _Run:
    """One run over the tickets of all projects."""

    def __init__(self, config: paths.HarnessPaths, now: float) -> None:
        self.config, self.state, self.now = config, config.state, now
        self.world = desk.world(config.state, threads.machine())
        self.kept = _kept(config.state)
        self.place: Row = self.kept.setdefault("place", {})
        self.names: Row = self.kept.setdefault("names", {})
        self.setups: dict[str, Row] = {}
        self.rules: dict[str, leak.Ruleset] = {}
        self.tickets: dict[str, Row] = {}
        self.faults = older.known(self.state, self.world, now)

    def save(self, *names: str) -> None:
        with migration_view.writing(self.state, store(self.state)) as db:
            neighbours_list.keep_all(db, self.now, {name: self.kept[name] for name in names})  # fmt: skip

    def all(self, only: Collection[str]) -> None:
        if not _writes(self.state, self.world):
            return
        mine = _mine(self.state, self.world, self.now)
        due = [id_ for id_ in _due(self.state, mine, self.now) if not only or id_ in only]  # fmt: skip
        away = ""
        rows: Row = {}
        try:
            rows = self.there([self.kept[id_]["key"] for id_ in due if self.kept.get(id_, {}).get("key")])  # fmt: skip
        except (HarnessError, KeyError, TypeError) as exc:
            away = _why(exc)
        for id_ in due:
            group, lines, mark = mine[id_]
            one: Row = self.kept.setdefault(id_, {})
            why = away
            if not away:
                try:
                    if self.group(group, lines, one, rows):
                        one["mark"] = mark
                        for name in ("tries", "next", "failed"):
                            one.pop(name, None)
                except (HarnessError, KeyError, TypeError) as exc:
                    why = _why(exc)
                    if _away(exc):
                        # So the others wait as well.
                        away = why
            if why:
                tries = one["tries"] = one.get("tries", 0) + 1
                one["next"] = self.now + min(LEAST_S * 2 ** min(tries - 1, 6), LONGEST_S) - 1  # fmt: skip
                since = one.setdefault("failed", self.now)
                one["says"] = f"The board hasn't taken its last change since {_clock(since)}: {why}"  # fmt: skip
            self.save(id_, "names", "place")
        # Meanwhile somebody can have named another ticket for a group. Then theirs counts, and the next run moves to it.
        there = older.groups(self.state, desk.world(self.state, self.world.here), time.time())  # fmt: skip
        mine_ = {id_: said_ for id_, said_ in self.tickets.items() if id_ in there and there[id_].ticket in ("", said_["ticket"])}  # fmt: skip
        # All at once and with the time of now: an older one would push aside the look that is under way, once for each ticket.
        older.say_many(self.state, {}, time.time(), groups=mine_)
        self.tell()

    def tell(self) -> None:
        """Whoever leads the harness hears once if nothing arrives for an hour, and that is over when all has arrived."""
        late = [one for one in self.kept.values() if one.get("failed", self.now) <= self.now - LONGEST_S]  # fmt: skip
        if bool(late) != self.place.get("told", False):
            why = "For more than an hour a change of the older faults hasn't reached the board. `harness older` says of which groups, and why."  # fmt: skip
            heard = who_hears.matter(self.state, _PART, "OLDER FAULTS", why if late else "")  # fmt: skip
            # If nobody could be told, the next run tries again.
            self.place["told"] = bool(late) and heard
            self.save("place")

    def there(self, keys: Sequence[str]) -> Row:
        """How the tickets stand, in one call for all."""
        if not keys:
            return {}
        asked = f"key in ({', '.join(sorted({*keys}))})"
        return {row["key"]: row for row in colophon_tickets.call(["issue", "list", asked, "--all", "--limit", "200", "--json"], timeout=60)}  # fmt: skip

    # ---- What it says ----------------------------------------------------------------------------------------------------

    def screened(self, repo: str, text: str) -> str:
        """The rule that a text meets. Empty if it may go out."""
        if repo not in self.rules:
            at = older.folder(self.state, repo) or self.config.home
            self.rules[repo] = WorkspaceScan(self.config).ruleset(at)
        try:
            colophon_tickets.ensure_no_leaks([("text", text)], self.rules[repo])
        except HarnessError as exc:
            if exc.code != "work_leak_detected":
                raise
            return str((exc.detail or {}).get("pattern", "a private name"))
        return ""

    def name(self, repo: str, who: Address) -> str:
        """What a thread is called. It keeps the name that it had first, or each new title would change all its lines."""
        key = "\t".join(who)
        if key not in self.names:
            title = self.world.titles.get(self.world.now(who), self.world.titles.get(who, ("", 0)))[0]  # fmt: skip
            if not title:
                return f"the thread {who[1]}"
            short = desk.unit_of(title)
            self.names[key] = "" if self.screened(repo, short) else short
        return self.names[key] or "an agent whose name may not be shown"

    def line(self, group: Group, one: Fault) -> tuple[str, str]:
        head = f"{one.weight} · "
        what = " ".join(one.what.split())
        short = _cut(what, _LETTERS - len(head))
        note = [what] if short != what else []
        where = f"Where: {one.path}:{one.line}" + f" ({one.place})" * bool(one.place)
        note.append(where + f", also {one.also}" * bool(one.also))
        if one.day:
            note.append(f"When: {one.day}")
        if one.who and one.who != group.who and one.state not in _THROUGH:
            until = f" until {_clock(one.due)}" if one.due else ""
            note.append(f"{self.name(group.repo, one.who)} has this one{until}.")
        if one.came:
            note.append(f"It came with {one.came}.")
        if one.gone and one.state not in _THROUGH:
            note.append("Its place is no longer in the live version. Is the fault gone too?")  # fmt: skip
        if one.repair:
            note.append(f"Repair: {one.repair}")
        if one.state == MENDED:
            note.append(f"Its repair is ready in {one.commit[:12]} and isn't live yet.")
        elif one.state == CLOSED:
            note.append(f"Its repair {one.commit[:12]} is live.")
        elif one.state == NOT:
            note.append(f"This was no fault: {one.why or 'nobody has said why'}")
        # One that came with a file has its report in it, and whoever has added that file hasn't found it.
        by = one.source or self.name(group.repo, one.reader)
        if one.source and self.screened(group.repo, one.source):
            by = "a report whose name may not be shown"
        note.append(f"From: {by}. ID {one.id}")
        return head + short, "\n".join(note)

    def text(self, group: Group, cause: str) -> str:
        if cause.lower().startswith("none"):
            more = cause.partition(":")[2].strip()
            first = f"These faults have no common cause, they are only neighbours{f': {more}' if more else '.'}"  # fmt: skip
        elif cause:
            first = f"What they have in common, and what is repaired once: {cause}"
        elif group.rest:
            first = "These faults belong to no group yet. An agent reads each of them and puts it where it belongs."  # fmt: skip
        else:
            first = "Nobody has looked through these faults together yet."
        who = "nobody yet"
        if group.who:
            until = f", until {_clock(group.due)}" if group.due else ""
            who = f"{self.name(group.repo, group.who)}{until}"
        else:
            who += f". It waits since {_clock(group.at)}"
        return "\n\n".join(
            (
                first,
                f"Who has it: {who}.",
                "Each line below is one fault. It is ticked when its repair is live, or when there was no fault.",
                "---",
                f"The harness writes this text and those lines by itself, for the group {group.id}. What you write beside it stays.",
            )
        )

    def want(self, group: Group, lines: list[Fault], kept: Row) -> Want:
        held: dict[str, str] = {}

        def hides(key: str, what: str, *said: str) -> bool:
            if rule := self.screened(group.repo, "\n".join(said)):
                held[key] = f"{held.get(key, '')} {what} isn't shown on the board: a private name or a key stands in it ({rule}).".strip()  # fmt: skip
            return bool(rule)

        title = group.name or (lines[0].what if lines and not group.rest else "")
        if not title and group.rest:
            title = "Older faults that are still by themselves" + (f", for {self.name(group.repo, group.lead)}" if group.lead else "")  # fmt: skip
        title = _cut(title, 200)
        if not title or hides(group.id, "Its name", title):
            title = f"A group whose name may not be shown, {group.id}"
        cause = group.cause
        if cause and hides(group.id, "Its cause", cause):
            cause = f"it may not be shown here. `harness older` has it, under {group.id}."  # fmt: skip
        fields: Row = {
            "summary": title,
            "description": self.text(group, cause),
            "due": _moment(group.due) if group.due and group.who else None,
            "worker": _talk(group.who),
            "outcome": _OUTCOME,
        }
        if group.under:
            fields["parent"] = group.under
        order: dict[str, int] = kept.setdefault("order", {})
        for one in lines:
            title, note = self.line(group, one)
            if hides(one.id, "Its line", title, note):
                title, note = (
                    f"{one.weight} · a line that may not be shown, {one.id}",
                    None,
                )
            place = _BAND * _WEIGHTS.index(one.weight) + order.setdefault(one.id, len(order))  # fmt: skip
            fields |= {f"{one.id}.title": title, f"{one.id}.note": note, f"{one.id}.position": place}  # fmt: skip
            fields[f"{one.id}.state"] = "done" if one.state in _THROUGH else "open"
            if one.state not in _THROUGH:
                fields[f"{one.id}.conversation"] = _talk(one.who or group.who)
                fields[f"{one.id}.due"] = _moment(one.due) if one.who and one.due else None  # fmt: skip
        if kept.get("left"):
            # It goes on in another ticket, so here only its lines go.
            fields = {}
        if self.place.get("silent", 0) > self.now - _DAY:
            fields = {key: value for key, value in fields.items() if not key.endswith(("worker", ".conversation"))}  # fmt: skip
        here = {one.id for one in lines}
        # One that nobody knows any more isn't one that has moved.
        left = {id_ for id_ in _begun(kept.get("wrote", {})) - here if id_ in self.faults}  # fmt: skip
        return Want(fields, lines, left, held)

    # ---- Where it goes ---------------------------------------------------------------------------------------------------

    def project(self, group: Group, kept: Row) -> str:
        for key in (group.ticket, kept.get("key"), group.under):
            if key:
                return key.partition("-")[0]
        at = older.folder(self.state, group.repo)
        if at and (found := _project(at)):
            return found
        # The machine that has the repository knows what somebody has said there.
        said_ = [board["projects"][group.repo] for _, part in sorted(self.world.older.items()) if group.repo in (board := part.get("board", {})).get("projects", {})]  # fmt: skip
        if said_:
            return said_[0]
        if self.place.get("asked", 0) <= self.now - _DAY:
            self.place |= {"projects": colophon_tickets.list_projects(), "asked": self.now}  # fmt: skip
        if at:
            return colophon_tickets.discover_project(at, projects=self.place["projects"])[0]  # fmt: skip
        # It lies on another machine, and what it is called there is known here as well.
        name = older.work(self.world).names.get(group.repo, "")
        return colophon_tickets.project_named([name], self.place["projects"])

    def setup(self, project: str) -> Row:
        if project not in self.setups:
            self.setups[project] = colophon_tickets.call(["project", "export", project])
        return self.setups[project]

    def kind(self, project: str, above: bool) -> tuple[str, bool, bool]:
        """The type for a ticket or for a subject, and whether it asks for an assignee and for a subject.

        A fault is a bug where there is such a type. One that needs no subject goes before one that does."""
        needs = colophon_tickets.parse_project_requirements(self.setup(project))
        found: list[tuple[bool, bool, int, str, bool]] = []
        for n, one in enumerate(needs.types):
            if one.subtask or (one.level > 0) != above:
                continue
            asks = colophon_tickets.CreateFields(issue_type=one.id)
            lacks = {*(needs.missing(asks, has_description=True) or ())}
            if lacks <= {"assignee", "parent"}:
                found.append(("parent" in lacks, one.name.casefold() != "bug", n, one.id, "assignee" in lacks))  # fmt: skip
        if not found:
            raise pieces.No("older_no_type", f"{project} has no type of ticket that can be opened without fields of its own.")  # fmt: skip
        parent, _, _, id_, assignee = min(found)
        return id_, assignee, parent

    def opens(self, project: str, ref: str, fields: Row, above: bool = False, lines: Sequence[Row] = ()) -> Row:  # fmt: skip
        """Open a ticket once. Colophon keeps its reference for good, so whoever tries again gets the one that is there."""
        kind, assignee, parent = self.kind(project, above)
        if parent and not fields.get("parent"):
            fields["parent"] = self.subject(project)
        said_ = [f"--{name}={fields[name]}" for name in ("summary", "description", "parent") if fields.get(name)]  # fmt: skip
        args = ["issue", "create", "--project", project, "--type", kind, *said_, "--client-ref", ref, "--json"]  # fmt: skip
        args += ["--assignee", "me"] * assignee + ["--work-file", "-"] * bool(lines)
        try:
            return colophon_tickets.call(args, stdin=json.dumps(lines) if lines else "")
        except TicketCallError:
            try:
                return self.view(f"ref:{ref}")
            except TicketCallError:
                pass
            raise

    def subject(self, project: str) -> str:
        """Where a ticket stands that needs a subject and has none yet."""
        name = f"subject:{project}"
        if name not in self.kept:
            text = "Groups of faults that were there before the work in which somebody saw them. Whoever looks one through moves it to its own subject."  # fmt: skip
            row = self.opens(project, _id(name), {"summary": SUBJECT, "description": text}, above=True)  # fmt: skip
            self.kept[name] = {"key": row["key"]}
            self.save(name)
        return self.kept[name]["key"]

    def view(self, key: str) -> Row:
        try:
            return colophon_tickets.call(["issue", "view", key, "--json"])
        except TicketCallError as exc:
            if "was deleted" in exc.reason:
                raise _Deleted from None
            raise

    def silent(self, exc: TicketCallError) -> bool:
        """Whether this workspace takes no threads on its tickets. Then none is sent for a day."""
        off = "onversation references are off" in exc.reason
        if off:
            self.place["silent"] = self.now
        return off

    # ---- One group -------------------------------------------------------------------------------------------------------

    def group(self, group: Group, lines: list[Fault], kept: Row, rows: Row) -> bool:
        """Whether its ticket says all of it now."""
        try:
            return self.goes(group, lines, kept, rows)
        except _Deleted:
            kept["says"] = f"Somebody has deleted {kept.get('key', 'its ticket')}, so it has none. `harness older ticket` gives it another one."  # fmt: skip
            kept["held"] = {}
            return True

    def goes(self, group: Group, lines: list[Fault], kept: Row, rows: Row) -> bool:
        if not (project := self.project(group, kept)):
            kept["says"] = "It isn't on a board: nobody has said which project its repository has there, and no name fits. In its checkout: `harness work config --project KEY`."  # fmt: skip
            # Somebody may give it one, and nothing in the group changes with that.
            kept["again"] = self.now + _DAY
            return True
        if group.ticket and kept.get("key", group.ticket) != group.ticket:
            # Somebody has named another ticket for it.
            old: Row = {**kept, "left": group.ticket}
            with suppress(_Deleted):
                gone = self.steps(group, [], old, rows.get(kept["key"]))
                if not gone or not old.get("done") and any(not _somebodys(fault, old) for fault in _begun(old["wrote"])):  # fmt: skip
                    # While its lines still stand there, the same fault would be on two tickets.
                    raise TicketCallError("older_board_moved", f"its lines still stand in {kept['key']}.")  # fmt: skip
            kept.clear()
        if group.ticket:
            kept.setdefault("key", group.ticket)
        elif kept.get("key"):
            self.tickets[group.id] = {"ticket": kept["key"]}
        for name in ("wrote", "theirs", "off"):
            kept.setdefault(name, {})
        if kept.get("key"):
            return self.steps(group, lines, kept, rows.get(kept["key"]))
        try:
            row = self.first(project, group, lines, kept)
        except TicketCallError as exc:
            if not self.silent(exc):
                raise
            row = self.first(project, group, lines, kept)
        self.tickets[group.id] = {"ticket": kept["key"]}
        return self.steps(group, lines, kept, row)

    def first(self, project: str, group: Group, lines: list[Fault], kept: Row) -> Row | None:  # fmt: skip
        want = self.want(group, lines, kept)
        # Colophon takes only open lines with a new ticket, and neither its day nor its agent. They follow at once.
        sent = {key: "open" if key.endswith(".state") else value for key, value in want.fields.items() if key not in ("due", "worker")}  # fmt: skip
        # An earlier try may have arrived with a line that belongs to another group by now.
        kept["sending"] = kept.get("sending", {}) | sent
        self.save(group.id)
        row = self.opens(
            project, _id(group.id), sent, lines=self.items(group.id, kept, sent)
        )
        kept |= {"key": row["key"], "mine": True}
        # One that was there already comes with its text: an earlier try has arrived after all, or another machine was first.
        found = "description" in row
        if not found:
            kept |= {"wrote": sent, "text": sent["description"], "version": row["version"], "status": row["status"]}  # fmt: skip
            kept.pop("sending")
        self.save(group.id)
        return None if found else row

    def items(self, group: str, kept: Row, fields: Row) -> list[Row]:
        """These fields as the lines that Colophon takes."""
        found: dict[str, Row] = {}
        for key, value in fields.items():
            fault, _, name = key.partition(".")
            if name or value == _OFF:
                one = found.setdefault(fault, {"id": _id(fault, kept["off"].get(fault, 0))})  # fmt: skip
                one |= {name: value, "kind": "todo"} if name else {"remove": True}
            elif key == "outcome":
                found[key] = {"id": _id(f"{group} outcome"), "kind": "criterion", "title": value, "proof_required": False, "human_required": False}  # fmt: skip
        # A line that is new has nothing to be taken away from it.
        new = {fault for fault in found if f"{fault}.title" not in kept["wrote"]}
        return [{name: value for name, value in one.items() if value is not None or fault not in new} for fault, one in found.items()]  # fmt: skip

    def steps(self, group: Group, lines: list[Fault], kept: Row, row: Row | None) -> bool:  # fmt: skip
        """Read what is there if somebody else was there, write what differs, and open or close it."""
        for _ in range(3):
            try:
                return self.step(group, lines, kept, row)
            except TicketCallError as exc:
                if not self.silent(exc) and self.view(kept["key"])["version"] == kept.get("version"):  # fmt: skip
                    raise
                # Somebody has changed it in between.
                row = None
        return False

    def step(self, group: Group, lines: list[Fault], kept: Row, row: Row | None) -> bool:  # fmt: skip
        want = self.want(group, lines, kept)
        if row is None or kept.get("sending") or row["version"] != kept.get("version"):
            row = self.settle(group, kept, want)
        for key in [key for key, value in kept["theirs"].items() if key in want.fields and value == want.fields[key]]:  # fmt: skip
            # Both say the same now, so it is the program's again.
            kept["wrote"][key] = kept["theirs"].pop(key)
        for key in [key for key, value in kept["theirs"].items() if value is None and key.endswith(("worker", ".conversation")) and want.fields.get(key) != kept["wrote"].get(key)]:  # fmt: skip
            # Somebody has taken the agent off, and by now the group has another one.
            kept["wrote"][key] = kept["theirs"].pop(key)
        done, hand = row.get("status_category") == "done", kept.get("hand", False)
        kept["done"] = done
        if "status" not in kept:
            # Nobody here has seen it before. The ticket itself knows who made the last step.
            hand = kept["hand"] = self.person(kept["key"])
            kept |= {"status": row["status"], "closed": done}
        if row["status"] == kept.pop("moving", None):
            # The answer to the program's own step was lost.
            kept |= {"status": row["status"], "closed": done}
        if row["status"] != kept["status"]:
            hand = kept["hand"] = hand or done or kept.pop("closed", False) or self.person(kept["key"])  # fmt: skip
            kept["status"] = row["status"]
        open_ = [one for one in lines if one.state not in _THROUGH]
        kept["held"] = want.held
        news = [want.held.pop(group.id)] if group.id in want.held else []
        many = f"{len(open_)} of its faults {'is' if len(open_) == 1 else 'are'} open"
        kept.pop("again", None)
        try:
            if done and open_ and not hand:
                self.moves(
                    group.id, kept, self.view(kept["key"]), "todo", f"{many} again."
                )
                done = False
            if not done:
                self.writes(group, kept, want)
                if not open_ and not hand and (lines or kept["off"]):
                    if kept.get("waits", [0])[0] == kept["version"]:
                        raise _Stays(kept["waits"][1])
                    self.closes(group, kept, lines)
        except _Stays as exc:
            what = f"{many} again" if open_ else "All its lines are through"
            news.append(f"{what}, but {kept['key']} stays {'closed' if done else 'open'}: {exc}")  # fmt: skip
            # What it waits for is somebody else's to do, so one look an hour says whether they have.
            kept |= {"waits": [kept["version"], str(exc)], "again": self.now + LONGEST_S - 1}  # fmt: skip
        if done and hand:
            news.append(f"Somebody has closed {kept['key']} by hand, so it stays closed{f', though {many}' if open_ else ''}.")  # fmt: skip
        if hand and not done:
            news.append(f"Somebody has moved {kept['key']} by hand, so the program moves it no more.")  # fmt: skip
        kept["says"] = " ".join([*news, *_theirs(kept, open_, want.fields)])
        return True

    def person(self, key: str) -> bool:
        """Whether the last step was made by a person at the screen, and not by an agent."""
        past = colophon_tickets.call(["issue", "history", key, "--limit", "50", "--json"])  # fmt: skip
        return next((one.get("via") == "dashboard" for one in past if "status" in (one.get("fields") or ())), False)  # fmt: skip

    def settle(self, group: Group, kept: Row, want: Want) -> Row:
        """What stands there in another way than the program has written it is somebody else's from now on."""
        row = self.view(kept["key"])
        items, version = _pages("work", "list", kept["key"], of="items")
        if version != row["version"]:
            raise TicketCallError("older_board_moved", "Somebody is changing it right now.")  # fmt: skip
        wrote, theirs, off = kept["wrote"], kept["theirs"], kept["off"]
        sent: Row = kept.get("sending", {})
        fresh, touched = False, set[str]()
        if not wrote and row.get("client_ref") == _id(group.id):
            # Opened by the program, and nobody here knows with which words. What no person has touched since is ours.
            kept["mine"] = True
            past = colophon_tickets.call(["issue", "history", kept["key"], "--limit", "200", "--json"])  # fmt: skip
            touched, fresh = _touched(past), any(one["version"] == 1 for one in past)
        text = row.get("description") or ""
        there: Row = {
            "summary": row["summary"],
            "parent": row.get("parent"),
            "due": row.get("due_at") or row.get("due"),
            "worker": ticket_marks.holder(row) or None,
            # One that the project or a person has given it is as good.
            "outcome": _OUTCOME
            if any(one["kind"] == "criterion" for one in items)
            else None,
        }
        own = [part for part in (sent.get("description"), wrote.get("description")) if part]  # fmt: skip
        if part := next(
            (part for part in own if part in text), text if own or fresh else ""
        ):
            there["description"] = part
        ids = {_id(fault, off.get(fault, 0)): fault for fault in {*_begun(want.fields), *_begun(wrote), *_begun(sent)}}  # fmt: skip
        there |= _flat(items, ids)
        if fresh:
            # A line that a person has taken off before this one looked. Colophon never takes its ID again.
            theirs |= {fault: _OFF for fault in _begun(want.fields) - _begun(there) if f"{_id(fault)}.title" in touched}  # fmt: skip
        for fault in _begun(wrote) - _begun(there):
            for name in _LINE:
                wrote.pop(f"{fault}.{name}", None)
            if sent.get(fault) == _OFF:
                off[fault] = off.get(fault, 0) + 1
            else:
                theirs[fault] = _OFF
        for key, value in there.items():
            fault, _, name = key.partition(".")
            whose = {"work", f"{_id(fault, off.get(fault, 0))}.{name}"} if name else {"working_in" if key == "worker" else key}  # fmt: skip
            if (fresh and not whose & touched) or value == sent.get(key, want.fields.get(key)) or value == want.fields.get(key):  # fmt: skip
                wrote[key] = value
                theirs.pop(key, None)
            elif value != wrote.get(key):
                theirs[key] = value
            elif fresh and value is None:
                # A person has taken it off. What the group says now is what they have taken.
                theirs[key], wrote[key] = None, want.fields.get(key)
        kept |= {"text": text, "version": row["version"]}
        kept.pop("sending", None)
        return row

    def writes(self, group: Group, kept: Row, want: Want) -> None:
        """What differs from what was written, in at most two calls."""
        wrote, theirs, off = kept["wrote"], kept["theirs"], kept["off"]
        differs = {key: value for key, value in want.fields.items() if not {key, key.partition(".")[0]} & theirs.keys() and value != wrote.get(key)}  # fmt: skip
        differs |= {fault: _OFF for fault in want.left if not _somebodys(fault, kept)}  # fmt: skip
        text = kept.get("text", "")
        if block := differs.get("description"):
            old = wrote.get("description", "")
            text = text.replace(old, block, 1) if old and old in text else f"{text}\n\n{block}".strip()  # fmt: skip
            if len(text.encode()) > _LARGEST:
                del differs["description"]
        if not differs:
            return
        kept["sending"] = differs
        self.save(group.id)
        args: list[str] = []
        for name in _FIELDS.keys() & differs.keys():
            value = text if name == "description" else differs[name]
            if name == "worker":
                args += ["--working-in", json.dumps(value) if value else "clear"]
            else:
                args += ["--set", f"{name}={'null' if value is None else value}"]
        if args:
            row = colophon_tickets.call(["issue", "edit", kept["key"], *args, "--if-version", str(kept["version"]), "--json"])  # fmt: skip
            kept |= {"version": row["version"], "text": text}
        if items := self.items(group.id, kept, differs):
            self.work(kept, items)
        for key, value in differs.items():
            if value == _OFF and "." not in key:
                off[key] = off.get(key, 0) + 1
                for name in _LINE:
                    wrote.pop(f"{key}.{name}", None)
            else:
                wrote[key] = value
        kept.pop("sending")
        self.save(group.id)

    def work(self, kept: Row, items: Sequence[Row]) -> None:
        row = colophon_tickets.call(["work", "update", kept["key"], "--if-version", str(kept["version"]), "--file", "-"], stdin=json.dumps(items))  # fmt: skip
        kept["version"] = row["issue_version"]

    def closes(self, group: Group, kept: Row, lines: list[Fault]) -> None:
        """The last line is through. Colophon closes nothing as done that still has something open in it."""
        row = self.view(kept["key"])
        live = sum(one.state == CLOSED for one in lines)
        if not lines and not kept.get("mine"):
            return
        items = _pages("work", "list", kept["key"], of="items")[0]
        if open_ := sum(one["kind"] == "todo" and one["state"] != "done" for one in items):  # fmt: skip
            raise _Stays(f"{open_} other line{'s' * (open_ > 1)} in it {'are' if open_ > 1 else 'is'} open.")  # fmt: skip
        # The program fulfils its own outcome, and in a ticket that it has opened those that the project gives to each one.
        asks = [one for one in items if one["kind"] == "criterion"]
        own = [one for one in asks if one["id"] == _id(f"{group.id} outcome") or (kept.get("mine") and one.get("origin"))]  # fmt: skip
        if others := sum(one["state"] != "met" for one in asks if one not in own):
            raise _Stays(f"{others} other outcome{'s' * (others > 1)} in it {'are' if others > 1 else 'is'} not met.")  # fmt: skip
        if not lines:
            to = f" They stand in {kept['left']} now." if kept.get("left") else " They belong to other groups now."  # fmt: skip
            self.moves(
                group.id,
                kept,
                row,
                "cancelled",
                f"None of its faults is left here.{to}",
            )
            return
        if not asks:
            raise _Stays("somebody has taken off its outcome, and Colophon closes none without one.")  # fmt: skip
        if any(one["state"] == "failed" for one in own):
            raise _Stays("somebody has set an outcome of it to failed.")
        if any(one.get("human_required") or (one.get("proof_required") and not one.get("evidence")) for one in own if one["state"] != "met"):  # fmt: skip
            raise _Stays("it asks for a proof, or for a person's yes.")
        why = f"{_TICKED} {self.read(group, lines)}"
        ticks: list[Row] = [{"id": one["id"], "state": "met"} | ({"note": why} if str(one.get("note") or _TICKED).startswith(_TICKED) else {}) for one in own if one["state"] != "met"]  # fmt: skip
        if ticks:
            self.work(kept, ticks)
        none = len(lines) - live
        parts = [f"{live} repaired and live"] * bool(live) + [f"{none} {'was' if none == 1 else 'were'} no fault"] * bool(none)  # fmt: skip
        self.moves(group.id, kept, row, "completed", f"All its faults are through: {', '.join(parts)}.")  # fmt: skip

    def read(self, group: Group, lines: Sequence[Fault]) -> str:
        """Who has said GO to the repairs, and of how many nobody knows it."""
        live = [one.commit for one in lines if one.state == CLOSED]
        if not live:
            return "None of them needed a repair, so there was nothing to read."
        try:
            known = readings.known(self.state, self.world, self.now, {*live})
        except readings.broken():
            # That holds up no ticket whose faults are gone.
            return "Who has read the repairs could not be looked up."
        by = {commit: one.reader for commit in live if (one := known.of(commit)) and one.state == readings.GO}  # fmt: skip
        names = sorted({self.name(group.repo, one) for one in by.values()})
        parts = [f"Readers who said GO: {', '.join(names)}."] if names else []
        if none := sum(commit not in by for commit in live):
            parts.append(f"No reading was found for {none} of {len(live)} repaired lines.")  # fmt: skip
        return " ".join(parts)

    def moves(self, group: str, kept: Row, row: Row, to: str, why: str) -> None:
        """`to` is how it ends, or `todo` for one that opens again."""
        steps = [one for one in row["transitions"] if not one.get("person_only") and {*one.get("checks", ())} <= {"comment_required"}]  # fmt: skip
        if to == "todo":
            steps = [one for one in steps if one["to_category"] != "done"]
            steps.sort(key=lambda one: (one["to"] != kept.get("before"), one["to_category"] != "todo"))  # fmt: skip
        else:
            steps = [one for one in steps if one.get("outcome") == to]
        if not steps:
            raise _Stays("its workflow has no such step that a program may take.")
        step = steps[0]
        flows: list[Row] = self.setup(kept["key"].partition("-")[0])["workflows"]
        rules: list[Row] = [rule for flow in flows for one in flow["transitions"] if one["id"] == step["id"] for rule in one.get("conditions", ())]  # fmt: skip
        kinds: list[str] = [rule["comment_required"]["kind"] for rule in rules if "kind" in (rule.get("comment_required") or ())]  # fmt: skip
        args = ["issue", "move", kept["key"], step["name"], "--if-version", str(kept["version"]), f"--comment={why}", "--json"]  # fmt: skip
        kept |= {"before": row["status"], "moving": step["to"]}
        self.save(group)
        after = colophon_tickets.call([*args, "--kind", kinds[0]] if kinds else args)
        kept.pop("moving")
        kept |= {"status": after["status"], "version": after["version"], "closed": to != "todo", "done": to != "todo"}  # fmt: skip


def _somebodys(fault: str, kept: Row) -> bool:
    """Whether somebody else has said something in this line, so that it stays. That they took its agent off is nothing in it."""
    return any(key.startswith(fault) and (value is not None or not key.endswith(".conversation")) for key, value in kept["theirs"].items())  # fmt: skip


def _touched(past: Sequence[Row]) -> set[str]:
    """What a person has changed at the screen: a field of the ticket by its name, one of a line as `ID.name`, and `work` if
    nobody can say which lines."""
    found: set[str] = set()
    for one in past:
        if one.get("via") != "dashboard":
            continue
        changes: Row = one.get("changes") or {}
        work: Row = changes.get("work") or {}
        items: list[Row] = work.get("items") or []
        found |= {name for name in one.get("fields") or () if name != "work" or not items}  # fmt: skip
        for item in items:
            before: Row = item.get("from") or {}
            after: Row = item.get("to") or {}
            found |= {f"{item['id']}.{name}" for name in _LINE if before.get(name) != after.get(name)}  # fmt: skip
    return found


def _theirs(kept: Row, open_: Sequence[Fault], fields: Row) -> list[str]:
    """What somebody else has set on the ticket, for the list. What it means for a single fault stands at that fault."""
    theirs = kept["theirs"]
    for one in open_:
        if theirs.get(f"{one.id}.state") == "done":
            kept["held"][one.id] = "Somebody has ticked its line by hand, though no repair of it is live."  # fmt: skip
        elif one.id in theirs:
            kept["held"][one.id] = f"Somebody has taken its line off {kept['key']}, so it stays off."  # fmt: skip
    own = [
        said_ for name, said_ in _FIELDS.items() if name in theirs and fields.get(name)
    ]
    return [f"On {kept['key']} the {' and the '.join(own)} {'are' if len(own) > 1 else 'is'} somebody's own, so the program leaves that alone."] if own else []  # fmt: skip


def _away(exc: Exception) -> bool:
    """Whether it isn't about this ticket: the program is missing, nobody is signed in, or Colophon can't be reached."""
    if isinstance(exc, TicketCallError):
        return exc.reason.lower().startswith(("could not reach", "your session", "not signed in"))  # fmt: skip
    return isinstance(exc, HarnessError) and exc.code.startswith("colophon_")


def _why(exc: Exception) -> str:
    if isinstance(exc, TicketCallError):
        return exc.reason or exc.code
    if isinstance(exc, pieces.No):
        return exc.said
    if isinstance(exc, HarnessError):
        return {"colophon_not_installed": "this machine has no ticket program that it may run.", "colophon_timeout": "Colophon hasn't answered in time."}.get(exc.code, f"{exc.code}.")  # fmt: skip
    return f"Colophon's answer isn't as expected ({type(exc).__name__})."
