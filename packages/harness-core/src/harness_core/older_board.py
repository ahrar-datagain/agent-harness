"""The known faults on the tickets: the one hand that writes them there, for all machines and projects.

What stands on the tickets is read. What machines have said since is put in one word after the other, and what differs then is written, to the
version that was read. So two readers in one minute are no clash, and neither is a person who writes there at the same time: then all of it
is thought through once more. A copy of the lines is kept only so that they aren't read each time. If it is lost, the tickets have everything.

A fault goes to the ticket in which its like stands: the same function, or the same words about the same file. What fits nowhere waits in the
collecting ticket of its project, where whoever takes it finds what belongs together."""

import json
import re
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from itertools import batched, count, islice, zip_longest
from typing import Any, Final

from harness_core import (
    colophon_tickets,
    desk,
    neighbours,
    neighbours_list,
    older,
    older_git,
    older_told,
    pieces,
    running,
    ticket_marks,
    ticket_of,
    ticket_shows,
    ticket_writer,
    who_has,
    who_hears,
)
from harness_core.colophon_tickets import TicketCallError
from harness_core.neighbours import Row
from harness_core.neighbours_list import digest
from harness_core.older import (
    BACK,
    FOUND,
    GONE,
    GROUP,
    LIVE,
    MENDED,
    NO,
    NONE,
    OVER,
    READY,
    WEIGHTS,
    Fault,
    Word,
)
from harness_core.threads import Address
from harness_core.ticket_writer import BROKEN, FAULTS

LABEL: Final = "older-faults"
REST: Final = "Known faults that nobody has sorted yet"
_REST: Final = re.compile(
    r"^(?:Older|Known) faults\b.*\bnobody has sorted yet(?:, part \d+)?$"
)
MOST: Final = 25
"""So many open lines a collecting ticket takes. After that a second one begins, because nobody reads through more."""
_GONE: Final = "was removed"
"""What Colophon says of the number of a line that somebody has taken off."""
_SUBJECT: Final = "Known faults that were there before the work in which somebody saw them"  # fmt: skip
_OUTCOME: Final = "Every line is ticked, each because its repair is live or because it was no fault."  # fmt: skip
_ABOUT: Final = (
    "Each line below is one known fault, with its place and the day on which it happens. Whoever works here repairs the cause once. A line is "
    "ticked by itself when its repair is live, or when somebody has said why it is no fault."
)
_LOOSE: Final = "These faults belong to no group yet. Whoever takes one looks here first for others with the same cause, and puts them into one ticket."  # fmt: skip
_TITLE: Final = re.compile(rf"^(?:{'|'.join(WEIGHTS)}) (?:· |from a reading of )")
_HOLDER: Final = re.compile(r"\n*^Who has it: .*$", re.M)
_LINES: Final = re.compile(r"\n*^Each line below is one fault\. It is ticked when .*$", re.M)  # fmt: skip
_LAST: Final = re.compile(r"\n*^---\n+The harness writes this text and those lines by itself, for the group [0-9a-f]+\. What you write beside it stays\.$", re.M)  # fmt: skip
"""What the first version wrote below its group. Nobody keeps that up to date any more."""
_HOUR, _DAY = 3600, 86_400
TRIES: Final = 4
_KEEPS: Final = ("id", "kind", "title", "note", "state", "origin", "human_required", "proof_required", "evidence", "due", "conversation")  # fmt: skip


@dataclass
class Ticket:
    """One ticket with faults: the lines as they stand, and as they will."""

    key: str
    row: Row
    items: dict[str, Row]
    was: dict[str, Fault]
    now: dict[str, Fault]
    after: set[str] = field(default_factory=set[str])
    """The tickets that get a line from here. It is taken off here when it stands there."""

    @classmethod
    def of(cls, key: str, row: Row, items: Sequence[Row], open_: Mapping[str, Sequence[Any]]) -> Ticket:  # fmt: skip
        """`open_` is what was known of the open ones the last time. It says how grave one is that a person has renamed, as long as its line
        doesn't say it."""
        its = [one for item in items if item["kind"] == "todo" and (one := older.read(item))]  # fmt: skip
        was = {one.id: one._replace(weight=one.weight or "MEDIUM") for one in its}
        now = was | {one.id: one._replace(weight=open_[one.id][0]) for one in its if not one.weight and one.id in open_}  # fmt: skip
        return cls(key, row, {one["id"]: one for one in items}, {**now} if row["category"] == "done" else was, now)  # fmt: skip

    @property
    def project(self) -> str:
        return self.row.get("project") or self.key.rpartition("-")[0]

    @property
    def shut(self) -> bool:
        return self.row["category"] == "done"

    @property
    def newest(self) -> tuple[bool, str, int]:
        """What sorts tickets by time: an open one is newer than each that is closed, and of two closed ones the one that closed later."""
        number = self.key.rpartition("-")[2]
        return not self.shut, self.row.get("ended", ""), int(number) if number.isdecimal() else 0  # fmt: skip

    def open(self) -> list[Fault]:
        return [one for one in self.now.values() if not one.done]


def bring(run: ticket_writer.Run, who: Mapping[str, Sequence[Address]]) -> None:
    """Put what is new onto the tickets. `who` works on which ticket now."""
    _Board(run, who).all()


class _Board:
    def __init__(self, run: ticket_writer.Run, who: Mapping[str, Sequence[Address]]) -> None:  # fmt: skip
        self.run, self.state, self.now, self.who = run, run.state, run.now, who
        self.row: Row = run.kept.setdefault(FAULTS, {})
        for name in ("had", "tickets", "names", "called", "off", "bad", "ended", "alone", "open", "who", "past"):  # fmt: skip
            self.row.setdefault(name, {})
        self.parts = older.parts(run.state, run.world)
        self.projects: list[str] = run.place.get("projects", [])
        self.there: dict[str, Ticket] = {}
        self.new: dict[str, tuple[Fault, Word]] = {}
        self.hour = False
        self.last = digest(self.row)
        self.setups: dict[str, Row] = {}
        self.labels: dict[str, str] = {}
        self.names: Sequence[Mapping[str, str]] = ()
        self.runs = running.All(self.state)

    def all(self) -> None:
        words = [(key, word) for part in self.parts.values() for key, word in older.told(part).items() if key not in self.row["had"]]  # fmt: skip
        words.sort(key=lambda one: (one[1].at, one[0]))
        self.asks([word for _, word in words])
        for _ in range(TRIES):
            if self.round(words):
                break
        self.begins()
        self.anew()
        self.ends()
        self.tells()
        self.row.pop("trouble", None)
        self.notes()
        self.nobody()
        self.saves()

    # ---- What stands there -----------------------------------------------------------------------------------------------

    def asks(self, words: Sequence[Word]) -> None:
        """Read the tickets that have changed: all are asked for in one question every hour, and one that Colophon names at once."""
        known: Row = self.row["tickets"]
        if not 0 <= self.now - self.row.get("asked", 0) < _HOUR:
            self.hour, self.row["called"] = True, {}
            for repo, root in self.run.repos.items():
                self.label(
                    repo, root.name, older.project(root) or self.called(root.name)
                )
            rows = self.lists(f"labels = {LABEL}")
            rows |= self.named(({*known} or self.finds()) - rows.keys())
            self.reads(rows)
            self.row["tickets"], self.row["asked"] = rows, self.now
        elif touched := self.run.touched & known.keys():
            self.reads(self.named(touched))
        wanted = {key for word in words for key in (word.ticket, self.piece(word)) if key}  # fmt: skip
        if more := {key for key in wanted - self.row["tickets"].keys() if key.rpartition("-")[0] in self.projects}:  # fmt: skip
            self.reads(self.named(more))

    def finds(self) -> set[str]:
        """The tickets of pieces that have a line about a fault. Asked only where nothing is known yet."""
        found: set[str] = set()
        for project in self.projects:
            # harness: allow-loop-io once, a few pages for each project
            lines = pieces._pages("delivery", "todos", "--project", project, of="todos")[0]  # fmt: skip  # pyright: ignore[reportPrivateUsage]
            found |= {one["key"] for one in lines if _TITLE.match(one["title"])}
        return found

    def lists(self, asked: str) -> dict[str, Row]:
        rows: list[Row] = colophon_tickets.call(["issue", "list", asked, "--all", "--limit", "200", "--json"], timeout=90)  # fmt: skip
        return {row["key"]: {"version": row["version"], "category": row["status_category"], "summary": row["summary"], "ref": row.get("client_ref") or "", "group": LABEL in (row.get("labels") or ()), "parent": row.get("parent") or "", "ended": row.get("resolved_at") or ""} for row in rows}  # fmt: skip

    def named(self, keys: Collection[str]) -> dict[str, Row]:
        found: dict[str, Row] = {}
        for some in batched(sorted(keys), 100):
            # harness: allow-loop-io a hundred tickets with one question
            found |= self.lists(f"key in ({', '.join(some)})")
        return found

    def reads(self, rows: Mapping[str, Row]) -> None:
        def items(key: str) -> tuple[list[Row], int]:
            for n in range(TRIES):
                try:
                    return pieces._pages("work", "list", key, of="items")  # pyright: ignore[reportPrivateUsage]
                except TicketCallError as exc:
                    # Colophon answers only a few questions of one workspace at the same time.
                    if "busy" not in exc.reason or n == TRIES - 1:
                        raise
                    time.sleep(1 + n)
            raise AssertionError

        asks = [key for key, row in rows.items() if self.lines(key).get("version") != row["version"]]  # fmt: skip
        with ThreadPoolExecutor(2) as pool:
            for some in batched(asks, 10):
                for key, (its, version) in zip(some, pool.map(items, some), strict=True):  # fmt: skip
                    there = {one["id"] for one in its}
                    self.off(key, [one["id"] for one in self.lines(key).get("items", ()) if one["id"] not in there])  # fmt: skip
                    self.run.kept[_name(key)] = {**self.lines(key), "version": version, "items": [{name: one[name] for name in _KEEPS if one.get(name)} for one in its]}  # fmt: skip
                # What has been read isn't read again if this ends here.
                self.run.save(*map(_name, some))
        self.row["tickets"] |= rows
        self.saves()

    def saves(self) -> None:
        """What is known now, if it is another than before. Most looks change nothing."""
        if (now := digest(self.row)) != self.last:
            self.last = now
            self.run.save(FAULTS)

    def lines(self, key: str) -> Row:
        return self.run.kept.get(_name(key), {})

    def off(self, key: str, ids: Collection[str]) -> None:
        """Colophon never takes the number of a line again that somebody has taken off."""
        if ids:
            self.row["off"][key] = sorted({*self.row["off"].get(key, ()), *ids})

    def begins(self) -> None:
        self.there = {key: Ticket.of(key, row, self.lines(key).get("items", ()), self.row["open"]) for key, row in self.row["tickets"].items()}  # fmt: skip
        names: dict[str, list[str]] = self.row["names"]
        for one in self.there.values():
            for id_, old in one.now.items():
                if old.repo in names and (label := self.label(names[old.repo][0], old.repo)) != old.repo:  # fmt: skip
                    one.now[id_] = old._replace(repo=label)
                    if one.shut:
                        # Nothing can be written there any more. It is only found again by the new name.
                        one.was[id_] = one.was[id_]._replace(repo=label)

    def stands(self) -> dict[str, tuple[Ticket, Fault]]:
        """The one line of each fault that counts, those of the newest tickets first. A fault gets a second line when it comes back after
        its ticket has closed, because Colophon takes nothing in a closed one, and the old line says for good what held on that day. So an
        open line counts first, then the one that knows of more repairs that didn't hold, then the one of the newer ticket."""
        its: dict[str, tuple[Ticket, Fault]] = {}
        for ticket in sorted(self.there.values(), key=lambda one: one.newest, reverse=True):  # fmt: skip
            for one in ticket.now.values():
                if one.id not in its or _knows(ticket, one) > _knows(*its[one.id]):
                    its[one.id] = ticket, one
        return its

    # ---- What has been said ----------------------------------------------------------------------------------------------

    def round(self, words: Sequence[tuple[str, Word]]) -> bool:
        """Put everything in and write what differs. False if somebody was there in between, so that it has to be thought through again."""
        self.begins()
        had: dict[str, float] = self.row["had"]
        took = {key: self.takes(word) for key, word in words if key not in had}
        later: set[str] = set()
        self.mends()
        bad: set[str] = set()
        again = False
        away = ""
        # Whatever goes to another ticket stands there before it is taken off here.
        for one in sorted(self.there.values(), key=lambda one: (bool(one.after), one.key)):  # fmt: skip
            if one.now == one.was:
                continue
            name = one.project if one.row.get("new") else one.key
            mine: Row = self.row["bad"].get(name, {})
            if away or one.after & bad or self.now < mine.get("next", 0):
                bad.add(one.key)
                continue
            try:
                if one.row.get("new"):
                    # It is opened with open lines only. What is said of one that isn't comes in the next round.
                    later |= {one.key} if any(its.done for its in one.now.values()) else set()  # fmt: skip
                    self.opens(one)
                    again = True
                else:
                    self.puts(one)
                self.row["bad"].pop(name, None)
            except BROKEN as exc:
                bad.add(one.key)
                if isinstance(exc, TicketCallError) and self.moved(one):
                    again = True
                    continue
                self.run.fails(self.row["bad"].setdefault(name, {}), why := ticket_writer.reason(exc))  # fmt: skip
                away = why if ticket_writer.unreachable(exc) else ""
        had |= {key: self.now for key, word in words if (its := took.get(key)) is not None and bad.isdisjoint(its) and (later.isdisjoint(its) or word.kind in (FOUND, GROUP))}  # fmt: skip
        self.saves()
        return not again

    def moved(self, one: Ticket) -> bool:
        """Whether somebody has changed the ticket since it was read. Then that is known now."""
        if one.row.get("new"):
            return False
        before = self.lines(one.key).get("version")
        try:
            rows = self.named([one.key])
            self.reads(rows)
        except BROKEN:
            return False
        if not rows:
            # It was deleted, and with it whatever stood there.
            del self.row["tickets"][one.key]
            return True
        return rows[one.key]["version"] != before or rows[one.key]["category"] != one.row["category"]  # fmt: skip

    def fault(self, word: Word) -> Fault:
        """What it says, without a sentence that may not go out."""

        def clean(text: str) -> str:
            return self.run.clean({"repos": [word.repo]}, text)

        its = (word.what, word.path, word.place, word.also, word.day, word.came)
        what, path, place, also, day, came = map(clean, its)
        return Fault(word.id, word.weight, what, self.label(word.repo, word.name), path, word.line, place, also, day, came, self.piece(word), clean(word.known), READY if word.commit else "", word.commit[:12], by=self.by(word))  # fmt: skip

    def by(self, word: Word) -> str:
        """Who says it. A reader whose name may not go out is still one."""
        hides = partial(self.run.private, {"repos": [word.repo]})
        if not hides(word.by):
            return word.by
        name, *rest = word.by.rsplit(", ", 2)
        nobody = "a reader with a private name"
        said = ", ".join([nobody if hides(name) else name, *(part for part in rest if not hides(part))])  # fmt: skip
        return nobody if hides(said) else said

    def label(self, repo: str, name: str, project: str = "") -> str:
        """What a repository is called on the tickets: like its folder, unless that is a private name or another one is called so already.
        It is told by that, so once given it stays, until its name may not go out any more: that is asked each time."""
        names: dict[str, list[str]] = self.row["names"]
        name = " ".join(re.split(r"[\s,:]+", name))
        if not repo or not name:
            return ""
        if repo not in self.labels:
            hides, private = f"a repository {repo[:6]}", partial(self.run.private, {"repos": [repo]})  # fmt: skip
            given = [label for label, (id_, _) in names.items() if id_ == repo] or [name if name not in names else f"{name} {repo[:6]}"]  # fmt: skip
            self.labels[repo] = hides if hides in given or private(given[0]) else given[0]  # fmt: skip
        label = self.labels[repo]
        names[label] = [repo, project or (names[label][1] if label in names else "")]
        return label

    def project(self, word: Word) -> str:
        """The project in Colophon: that of its repository, or else the one that is called like the project of the reader in T3."""
        if word.project in self.projects:
            return word.project
        if found := next((its[1] for its in self.row["names"].values() if its[0] == word.repo), ""):  # fmt: skip
            return found
        return self.called(word.project)

    def called(self, name: str) -> str:
        """The project of Colophon with this name, asked once in an hour."""
        known: dict[str, str] = self.row["called"]
        if name and name not in known:
            self.names = self.names or colophon_tickets.list_projects()
            known[name] = colophon_tickets.project_named([name], self.names)
        return known.get(name, "")

    def piece(self, word: Word) -> str:
        """The ticket of the piece with which it is due. Many readers write only its number."""
        if word.piece.isdigit() and (project := self.project(word)):
            return f"{project}-{word.piece}"
        return word.piece if ticket_of.KEY.fullmatch(word.piece) else ""

    def takes(self, word: Word) -> set[str] | None:
        """Put one word in, and say which tickets it has changed. None if it has to wait: nobody knows its fault or its project yet, or only
        a newer version knows what it means."""
        if word.kind not in (FOUND, NO, MENDED, GROUP, GONE):
            return None
        if word.kind == FOUND and not self.project(word):
            return None
        said = self.fault(word)
        hit = self.find(word, said)
        if word.kind == FOUND:
            return self.found(word, said, hit)
        if not hit:
            return set() if self.now - word.at > _DAY else None
        ticket, old = hit
        if word.kind == GROUP:
            to = self.group(ticket.project, word.group, word.cause) if word.group else self.there.get(word.ticket)  # fmt: skip
            if not to or to.shut or old.done:
                return set()
            if all(one.id != old.id for one in to.open()):
                to.now[old.id] = old._replace(item="")
            its = [one for one in self.there.values() if old.id in one.now and one is not to and not one.shut]  # fmt: skip
            for one in its:
                del one.now[old.id]
                one.after.add(to.key)
            return {to.key, *(one.key for one in its)}
        if ticket.shut or old.done:
            return set()
        if word.kind == MENDED:
            new = old._replace(how=READY, of=word.commit[:12])
        elif word.kind == NO:
            new = old._replace(done=True, how=NONE, of=said.what)
        elif self.has(word, ""):
            new = old._replace(done=True, how=OVER, of=said.by)
        elif word.base:
            # That it is gone on a branch says nothing yet about the live version. It is gone when what was read is live.
            new = old._replace(how=READY, of=word.base[:12])
        else:
            return set()
        ticket.now[old.id] = new
        return {ticket.key}

    def find(self, word: Word, one: Fault) -> tuple[Ticket, Fault] | None:
        """Where the same fault stands already, by the line that counts. Its own number goes first, and an open ticket before a closed one.
        Many projects have a file of the same name. So of a report that doesn't know its repository only what stands in its own project can
        be the same."""
        its = sorted(self.stands().values(), key=lambda at: (at[0].shut, at[0].key))
        project = self.project(word)
        mine = {project, *(key.rpartition("-")[0] for key in (word.ticket, one.piece))} - {""}  # fmt: skip
        here = [(t, old) for t, old in its if t.project in mine or (old.repo and old.repo == one.repo)]  # fmt: skip
        ids = {one.id, _other(project, one.id)}
        exact = next(((t, old) for t, old in (here if word.kind == FOUND and not one.repo else its) if ids & _ids(old)), None)  # fmt: skip
        return exact or next(((t, old) for t, old in here if older.same(old, one)), None)  # fmt: skip

    def numbered(self, project: str, one: Fault, old: Fault | None) -> Fault:
        """The same report with the number under which it is noted. One that stands in another project already is another fault, made from the
        same words. A repair names it, and would tick both."""
        mine, its = _other(project, one.id), _ids(old) if old else set[str]()
        if mine in its or (one.id not in its and any(one.id in _ids(x) for t in self.there.values() if t.project != project for x in t.now.values())):  # fmt: skip
            return one._replace(id=mine)
        return one

    def found(self, word: Word, one: Fault, hit: tuple[Ticket, Fault] | None) -> set[str] | None:  # fmt: skip
        if project := self.project(word):
            one = self.numbered(project, one, hit[1] if hit else None)
        if hit:
            ticket, old = hit
            new = self.again(word, one, old)
            if not new:
                return None
            if new == old or (ticket.shut and new.done):
                return set()
            if not ticket.shut:
                ticket.now[old.id] = new
                return {ticket.key}
            # Colophon takes nothing in a closed ticket. So it goes on as a new line where its like stands now.
            one = new._replace(item="")
        if not project:
            return None
        ticket = self.there.get(word.ticket) or self.there.get(one.piece)
        if not ticket or ticket.shut:
            ticket = self.group(project, word.group, word.cause) if word.group else self.like(project, one)  # fmt: skip
        ticket.now[one.id] = one
        if not word.told:
            self.new[one.id] = one, word
        return {ticket.key}

    def again(self, word: Word, one: Fault, old: Fault) -> Fault | None:
        """A fault that stands there already, with what this word adds to it. The words that are there stay, and so does a tick from
        anybody but this program. None if it has to wait, because nobody can say yet whether its reader has seen the repair."""
        adds = {name: value for name in ("also", "day", "came", "known", "piece") if (value := getattr(one, name)) and not getattr(old, name)}  # fmt: skip
        if not old.path or (not old.repo and older.one_file(old, one) and (one.repo or len(one.path) > len(old.path))):  # fmt: skip
            adds |= {name: value for name in ("repo", "path", "line", "place") if (value := getattr(one, name))}  # fmt: skip
        if one.id not in _ids(old) and len(old.ids) < 100:
            adds["ids"] = f"{old.ids}, {one.id}".strip(", ")
        new = old._replace(**adds)
        # A page that somebody passes on is no second reader of it: written in the same minute, with the same name.
        page = ", ".join(one.by.rsplit(", ", 2)[1:])
        if one.by in old.by or (".md" in page and page in old.by):
            return new
        if WEIGHTS.index(one.weight) < WEIGHTS.index(old.weight):
            new = new._replace(weight=one.weight)
        other = one.by.partition(",")[0] not in old.by
        if other and len(old.by) < 400:
            new = new._replace(by=f"{old.by}, again {one.by}")
        if not old.done or old.how not in (LIVE, OVER):
            return new
        # Who has read a version without the repair can't know of it. What nobody can say after a day costs a look, and not a lost fault.
        had = self.has(word, old.of) if old.how == LIVE else other
        if had is None and word.base and self.now - word.at < _DAY:
            return None
        return new if had is False else _opens(new, f"found again by {one.by}")

    def has(self, word: Word, commit: str) -> bool | None:
        """Whether the version that a reader has read has this commit, or without one, whether it runs. None as long as nobody can say it,
        because one of the two isn't here."""
        runs = self.runs.of(word.repo)
        if not runs or not word.base:
            return None
        try:
            base, full = who_has.commits_of(runs.repo, [word.base, commit or word.base])
            pair = (base, full) if commit else (runs.tip, base)
            return bool(older_git.contains(runs.repo, {pair})) if all(pair) else None
        except BROKEN:
            return None

    # ---- Where it belongs ------------------------------------------------------------------------------------------------

    def like(self, project: str, one: Fault) -> Ticket:
        """The ticket with an open line at the same function, or with the most words in common about the same file. On 231 faults that people
        had put together by hand the function was right for 37 of 45. With no line to go by a program would only guess."""
        its = [ticket for ticket in self.there.values() if ticket.row["group"] and not ticket.shut and ticket.project == project]  # fmt: skip
        its.sort(key=lambda ticket: (bool(_REST.match(ticket.row["summary"])), ticket.key))  # fmt: skip
        if near := next((ticket for ticket in its if any(older.near(old, one) for old in ticket.open())), None):  # fmt: skip
            return near
        said = {*pieces.words(one.what)}
        many = Counter[str]()
        for ticket in its:
            same = [old for old in ticket.open() if one.path and old.path == one.path and old.repo in (one.repo, "")]  # fmt: skip
            many[ticket.key] = max((len(said & {*pieces.words(old.what)}) for old in same), default=0)  # fmt: skip
        first, second = [*many.most_common(2), ("", 0), ("", 0)][:2]
        if first[1] >= 2 and first[1] >= 1.3 * second[1]:
            return self.there[first[0]]
        rest = [ticket for ticket in its if _REST.match(ticket.row["summary"])]
        room = [ticket for ticket in rest if len(ticket.open()) < MOST]
        fits = max(room, key=lambda ticket: any(old.path == one.path for old in ticket.open()), default=None)  # fmt: skip
        many_ = sum(bool(_REST.match(ticket.row["summary"])) for ticket in self.there.values() if ticket.project == project)  # fmt: skip
        return fits or self.group(project, f"{REST}, part {many_ + 1}" if many_ else REST, "")  # fmt: skip

    def group(self, project: str, name: str, cause: str) -> Ticket:  # fmt: skip
        """The open ticket with this name, or a new one. Its number is made of the name, so that a try whose answer got lost is found."""
        name = older.cut(name, 200)
        for n in count():
            ref = older.line_id(f"{project}\n{name.casefold()}", n)
            its = (one for one in self.there.values() if one.project == project and not one.shut)  # fmt: skip
            if found := next((one for one in its if one.row["ref"] == ref or one.row["summary"].casefold() == name.casefold()), None):  # fmt: skip
                return found
            if all(one.row["ref"] != ref for one in self.there.values()):
                row = {"new": True, "project": project, "summary": name, "cause": cause, "ref": ref, "group": True, "category": "todo"}  # fmt: skip
                self.there[ref] = Ticket(ref, row, {}, {}, {})
                return self.there[ref]
        raise AssertionError

    # ---- What Git says ---------------------------------------------------------------------------------------------------

    def mends(self) -> None:
        """A tick for each fault whose repair is live, whoever made it and whichever machine has seen it."""
        of: dict[str, tuple[str, int]] = {}
        back, away = set[str](), set[str]()
        for part in self.parts.values():
            for id_, (commit, live) in part.get("mends", {}).items():
                if commit and (live or id_ not in of):
                    of[id_] = commit[:12], live
            back |= {commit[:12] for commit in part.get("back", ())}
            away |= {commit[:12] for commit in part.get("away", ())}
        stands = self.stands()
        for ticket in [*self.there.values()]:
            for id_, one in [*ticket.now.items()]:
                its = [of[name] for name in (id_, *one.ids.split(", ")) if name in of and of[name][0] not in one.past]  # fmt: skip
                commit, live = max(its, key=lambda one: one[1], default=("", 0))
                new, counts = one, stands[id_][0] is ticket
                if one.done and one.how == LIVE and counts and (one.of in back or self.undone(one)):  # fmt: skip
                    new = _opens(one, f"its repair {one.of} was taken back")
                elif (
                    one.done and one.how == LIVE and one.of in away and not ticket.shut
                ):
                    # The version went back for another reason. It comes again with the next one.
                    new = one._replace(done=False, how=READY)
                elif not one.done and one.how in (LIVE, NONE, OVER):
                    new = _opens(one, "somebody has opened it again")
                elif one.done or not commit:
                    pass
                elif live:
                    new = one._replace(done=True, how=LIVE, of=commit)
                elif one.how != READY or (self.hour and one.of != commit):
                    new = one._replace(how=READY, of=commit)
                if new != one and not ticket.shut:
                    ticket.now[id_] = new
                elif new != one and not new.done and counts:
                    self.like(ticket.project, one).now[id_] = new._replace(item="")

    def undone(self, one: Fault) -> bool:
        """Whether the repair came in under another number and was taken back. The machines only tell what was taken back by its own."""
        runs = self.runs.of(self.row["names"].get(one.repo, ("",))[0])
        try:
            return bool(runs and runs.tip and running.took_out(runs, one.path) and running.taken_back(runs.repo, one.of, runs.tip))  # fmt: skip
        except (*BROKEN, OSError):
            return False

    # ---- Write it --------------------------------------------------------------------------------------------------------

    def ops(self, one: Ticket) -> list[Row]:
        """What differs. All else on the ticket is somebody else's."""
        found: list[Row] = []
        for id_, new in one.now.items():
            old = one.was.get(id_)
            if new == old:
                continue
            title, note = older.said(new)
            row = {"title": title, "note": note, "state": "done" if new.done else "open"}  # fmt: skip
            off = self.row["off"].get(one.key, ())
            number = new.item or next(x for n in count() if (x := older.line_id(id_, n)) not in off)  # fmt: skip
            item = one.items.get(number, {})
            if old and new.repo and not old.repo:
                # The first version wrote a day and an agent to each line. Nobody would keep them up to date.
                row |= {name: None for name in ("due", "conversation") if item.get(name)}  # fmt: skip
            if differs := {name: value for name, value in row.items() if item.get(name) != value}:  # fmt: skip
                found.append({"id": number, "kind": "todo", **differs})
        gone = (old for id_, old in one.was.items() if id_ not in one.now)
        return [*found, *({"id": old.item or older.line_id(old.id), "remove": True} for old in gone)]  # fmt: skip

    def puts(self, one: Ticket) -> None:
        mine = self.lines(one.key)
        for ops in batched(self.ops(one), 50):
            fresh = [op["id"] for op in ops if "title" in op and op["id"] not in one.items]  # fmt: skip
            try:
                # harness: allow-loop-io fifty lines of one ticket with each call
                row = self.call(["work", "update", one.key, "--if-version", str(mine["version"]), "--file", "-"], ops)  # fmt: skip
            except TicketCallError as exc:
                if _GONE in exc.reason:
                    # Somebody had taken one of them off before this machine has looked. Another number is free.
                    self.off(one.key, fresh)
                # Whatever else it is, the ticket itself says whether the call has arrived.
                raise
            items = {**one.items}
            for op in ops:
                items[op["id"]] = {**items.get(op["id"], {}), **op}
            one.items = {id_: item for id_, item in items.items() if "remove" not in item}  # fmt: skip
            self.off(one.key, [op["id"] for op in ops if "remove" in op])
            mine |= {"version": int(row.get("issue_version") or row["version"]), "items": [*one.items.values()]}  # fmt: skip
            self.row["tickets"][one.key]["version"] = mine["version"]
            self.run.save(FAULTS, _name(one.key))
        self.run.wrote[one.key] = f"{self.run.wrote.get(one.key, '')} faults".strip()

    def call(self, args: Sequence[str], said: object = None) -> Row:
        return colophon_tickets.call(args, stdin="" if said is None else json.dumps(said))  # fmt: skip

    def opens(self, one: Ticket) -> None:
        """Open a ticket once, with its lines. Colophon keeps its reference for good, so a second try finds the one that is there."""
        kind, assignee, parent = self.kind(one.project)
        cause = self.run.clean({}, one.row["cause"])
        first = _LOOSE if _REST.match(one.row["summary"]) else cause and f"What they have in common, and what is repaired once: {cause}"  # fmt: skip
        one.now = {id_: its._replace(done=False, how="", of="") if its.done else its for id_, its in one.now.items()}  # fmt: skip
        lines = self.ops(one)
        asks = {"id": str(uuid.uuid4()), "kind": "criterion", "title": _OUTCOME, "proof_required": False, "human_required": False}  # fmt: skip
        self.make(one.row["ref"], ["--project", one.project, "--type", kind, f"--summary={self.run.clean({}, one.row['summary'])}", f"--description={f'{first}\n\n' * bool(first)}{_ABOUT}", f"--labels={LABEL}", *([f"--parent={parent}"] if parent else []), *["--assignee", "me"] * assignee, "--work-file", "-"], [*lines, asks])  # fmt: skip

    def make(self, ref: str, args: Sequence[str], said: object = None) -> str:
        try:
            row = self.call(["issue", "create", *args, "--client-ref", ref, "--json"], said)  # fmt: skip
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
        """The type for a ticket of faults, whether it asks for an assignee, and the subject that it asks for. A fault is a bug where there is
        such a type."""
        if project not in self.setups:
            self.setups[project] = self.call(["project", "export", project])
        needs = colophon_tickets.parse_project_requirements(self.setups[project])

        def fits(above: bool) -> list[tuple[bool, bool, int, str, bool]]:
            its = [(n, one, {*(needs.missing(colophon_tickets.CreateFields(issue_type=one.id, labels=(LABEL,)), has_description=True) or ())}) for n, one in enumerate(needs.types) if not one.subtask and (one.level > 0) == above]  # fmt: skip
            return sorted(("parent" in lacks, one.name.casefold() != "bug", n, one.id, "assignee" in lacks) for n, one, lacks in its if lacks <= {"assignee", "parent"})  # fmt: skip

        if not (its := fits(False)):
            raise pieces.No("older_no_type", f"{project} has no type of ticket that can be opened without fields of its own.")  # fmt: skip
        below, _, _, type_, assignee = its[0]
        if not below:
            return type_, assignee, ""
        parent = next((one.row["parent"] for one in self.there.values() if one.project == project and one.row["group"] and one.row.get("parent")), "")  # fmt: skip
        if not parent:
            _, _, _, above, me = fits(True)[0]
            parent = self.make(older.line_id(f"subject:{project}"), ["--project", project, "--type", above, f"--summary={_SUBJECT}", f"--description={_LOOSE}", *["--assignee", "me"] * me])  # fmt: skip
        return type_, assignee, parent

    def anew(self) -> None:
        """Once for each ticket of the first version, a few with each look: its text said who has it, and nobody would keep that up to
        date."""
        old = [one for one in self.there.values() if one.row["group"] and not one.shut and not self.lines(one.key).get("anew")]  # fmt: skip
        for one in old[:5]:
            mine = self.lines(one.key)
            row = self.call(["issue", "view", one.key, "--json"])
            if row["version"] != mine["version"]:
                self.reads(self.named([one.key]))
                continue
            text = str(row.get("description") or "")
            new = _LAST.sub("", _LINES.sub(f"\n\n{_ABOUT}", _HOLDER.sub("", text))).strip()  # fmt: skip
            if new != text:
                row = self.call(["issue", "edit", one.key, "--set", f"description={new}", "--if-version", str(row["version"]), "--json"])  # fmt: skip
                mine["version"] = self.row["tickets"][one.key]["version"] = row[
                    "version"
                ]
            mine["anew"] = True
            self.run.save(_name(one.key))

    # ---- When all are gone, and who has them -----------------------------------------------------------------------------

    def ends(self) -> None:
        """Close a ticket when its last line has its tick. One that asks for a person or a proof stays open, and so does one that somebody
        has opened again after that."""
        for one in self.there.values():
            lines = [item for item in one.items.values() if item["kind"] == "todo"]
            asks = [item for item in one.items.values() if item["kind"] == "criterion" and item["state"] != "met"]  # fmt: skip
            if not one.row["group"] or one.shut or not one.now or one.key in self.row["bad"] or any(item["state"] != "done" for item in lines):  # fmt: skip
                continue
            if self.row["ended"].get(one.key) == len(lines) or any(item["state"] == "failed" or item.get("human_required") or (item.get("proof_required") and not item.get("evidence")) for item in asks):  # fmt: skip
                continue
            none = sum(old.how == NONE for old in one.now.values())
            why = f"Its {len(one.now)} faults are gone{f', and {none} of them never was one' * bool(none)}." if len(one.now) > 1 else "Its one fault is gone."  # fmt: skip
            note = f"{why} The repairs came live with other pieces, and each of those has a reading of its own."  # fmt: skip
            try:
                there = ticket_writer.There(one.key)
                want = ticket_shows.Want(ticket_shows.LIVE, self.now, {}, [], None, why)
                mine: Row = self.run.kept.setdefault(one.key, {})
                if asks:
                    self.run.sends(one.key, mine, {}, ["work", "update", one.key, "--file", "-"], there, [{"id": item["id"], "state": "met", "note": note} for item in asks])  # fmt: skip
                if step := ticket_writer.target(there.row, ticket_shows.LIVE, True):
                    self.run.moves(one.key, mine, want, there, step)
                self.row["ended"][one.key] = len(lines)
                self.reads(self.named([one.key]))
            except BROKEN as exc:
                self.run.fails(self.row["bad"].setdefault(one.key, {}), ticket_writer.reason(exc))  # fmt: skip

    def tells(self) -> None:
        """Whoever works on a ticket hears once of a fault that has come there, unless they have heard of it with their verdict. What one
        report has found belongs to one piece. So of several it goes to the one who changes most of its files, at least half of them, and
        only if there is none, all are asked who has written it. On 27 December 2026 19 of 30 faults went to more than one, up to five."""
        by = defaultdict[tuple[str, Address, bool], list[Fault]](list)
        reports = defaultdict[tuple[str, str, str], list[tuple[Fault, Word]]](list)
        changes: Mapping[tuple[str, str], Mapping[Address, Mapping[str, float]]] = {}
        if self.new:
            with suppress(*neighbours.broken()), neighbours.opened(self.state) as db:
                changes = neighbours_list.active(db).changes if db else {}
        for id_, (one, word) in self.new.items():
            key = next((x.key for x in self.there.values() if id_ in x.now and not x.shut), "")  # fmt: skip
            if key:
                reports[key, one.came, "\t".join([*word.who, word.by])].append(
                    (one, word)
                )
        for (key, came, _), rows in reports.items():
            all_ = self.who.get(key) or self.who.get(came) or ()
            many, last, now_ = Counter[Address](), dict[Address, float](), self.run.world.now  # fmt: skip
            for _, word in rows:
                its = [(now_(who), max(at.values(), default=0)) for who, at in changes.get((word.repo, word.path), {}).items()]  # fmt: skip
                # Whoever has moved stands there twice.
                many.update({who for who, _ in its})
                last |= {who: max(last.get(who, 0), at) for who, at in sorted(its, key=lambda one: one[1])}  # fmt: skip
            mine = [who for who in all_ if 2 * many[now_(who)] >= len(rows)]
            mine.sort(key=lambda who: (many[now_(who)], last[now_(who)]))
            for who in mine[-1:] or all_:
                if [*who] != [*rows[0][1].who]:
                    by[key, who, len(all_) > 1 and not mine] += [one for one, _ in rows]
        for (key, who, several), its in by.items():
            text = older_told.given(key, its, any(one.piece for one in its), several)
            older_told.sends(self.state, self.run.world, who, f"{key} {' '.join(one.id for one in its)}", text, self.now)  # fmt: skip

    def nobody(self) -> None:
        """Whoever leads a project hears which tickets have a grave fault that nobody repairs. That they get fewer is said once an hour at
        most."""
        late = defaultdict[str, dict[str, str]](dict)
        open_ = (older.Open(id_, *said) for id_, said in self.row["open"].items())
        for key, grave in older.alone(open_, self.row["who"].keys()).items():
            late[self.there[key].project][key] = older.many(grave)
        told: Row = self.row["alone"]
        for project in {*late, *told}:
            its = late.get(project, {})
            keys, said = told.get(project, ([], False))
            if its.keys() == {*keys} and (said or not self.hour) or (its and its.keys() < {*keys} and not self.hour):  # fmt: skip
                continue
            first = sorted(its, key=lambda key: ("CRITICAL" not in its[key], key))
            why = f"Nobody works on {len(its)} ticket{'s' * (len(its) > 1)} with grave known faults (`harness older`). One agent for each, and what has one cause is repaired once: {'; '.join(f'{key} ({its[key]})' for key in first[:8])}{f' and {len(first) - 8} more' * (len(first) > 8)}" if its else ""  # fmt: skip
            folder = next((self.run.repos[repo] for repo, name in self.row["names"].values() if name == project and repo in self.run.repos), None)  # fmt: skip
            # harness: allow-loop-io once for each project in which there is a new one
            told[project] = [first, who_hears.matter(self.state, f"faults:{project}", f"FAULTS {project}", why[: desk.LETTERS], folder=folder)]  # fmt: skip
            if not its:
                del told[project]

    def notes(self) -> None:
        """What every machine has to know: which of its words stand there, which faults are open and which are over, and who has each ticket."""
        out = {key for part in self.parts.values() for key in part.get("out", {})}
        row = self.row
        row["had"] = {key: at for key, at in row["had"].items() if key in out or self.now - at < _DAY}  # fmt: skip
        for word in (word for part in self.parts.values() for word in older.told(part).values()):  # fmt: skip
            if word.name and word.repo:
                self.label(word.repo, word.name, self.project(word))
        open_ = [(ticket, one) for ticket in self.there.values() if not ticket.shut for one in ticket.open()]  # fmt: skip
        row["open"] = {one.id: [one.weight, older.cut(one.what, 120), row["names"].get(one.repo, ("",))[0], one.path, one.line, one.place, ticket.key, one.of if one.how == READY else "", one.ids] for ticket, one in open_}  # fmt: skip
        row["past"] = self.over()
        row["who"] = {key: [*who[-1]] for key in {ticket.key for ticket, _ in open_} if (who := self.who.get(key))}  # fmt: skip
        alone: Collection[str] = self.run.place.get("alone", ())
        for key, who in row["who"].items():
            # Elsewhere the one who keeps the tickets in step with the work writes this.
            if key.rpartition("-")[0] in alone and self.row["tickets"][key]["group"]:
                self.holds(key, (who[0], who[1]))

    def over(self) -> Row:
        """What became of the faults that are over, the newest tickets first. Each project has the same room, so a large one doesn't push a
        small one out."""
        by = defaultdict[str, Row](dict)
        for ticket, one in self.stands().values():
            if one.done:
                by[ticket.project][one.id] = [ticket.key, one.how, older.cut(one.of, 120), one.ids]  # fmt: skip
        in_turn = (one for each in zip_longest(*(its.items() for its in by.values())) for one in each if one)  # fmt: skip
        return dict(islice(in_turn, older.MOST_PAST))

    def holds(self, key: str, who: Address) -> None:
        talk = self.run.talk(who)
        mine = self.lines(key)
        if not talk or mine.get("worker") == talk:
            return
        try:
            there = ticket_writer.There(key)
            if ticket_marks.holder(there.row) != talk:
                want = ticket_shows.Want("", self.now, {}, [], who, "", desk.unit_of(self.run.world.titles.get(who, ("",))[0]))  # fmt: skip
                self.run.worker(key, self.run.kept.setdefault(key, {}), want, there)
            mine["worker"] = talk
            self.run.save(_name(key))
        except BROKEN:
            # It is tried again with the next look, and nothing else waits for it.
            return


def _name(key: str) -> str:
    return f"{FAULTS} {key}"


def _knows(ticket: Ticket, one: Fault) -> tuple[bool, int]:
    """How much of its fault a line knows. `past` only grows from one line to the next."""
    return not (ticket.shut or one.done), len(one.past)


def _other(project: str, id_: str) -> str:
    """The number of a fault whose own one stands in another project already. Without a repository both are made from the same words."""
    return digest([project, id_])[:8]


def _ids(one: Fault) -> set[str]:
    """Every number that this fault has."""
    return {one.id, *one.ids.split(", ")} - {""}


def _opens(one: Fault, why: str) -> Fault:
    """The same line, open again. A commit that didn't hold ticks it no second time."""
    past = f"{one.past}, {one.of}".strip(", ") if one.how == LIVE else one.past
    return one._replace(done=False, how=BACK, of=why, past=past)
