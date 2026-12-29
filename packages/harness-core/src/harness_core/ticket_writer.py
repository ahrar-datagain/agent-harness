"""The one writer of what is happening on the tickets: on one machine, for all projects, from what every machine has told.

Of a ticket only what the program has written itself is its own. Its words stand first in a field and end with a line that says so. What
others have written stands below, letter for letter. A step that somebody has ticked, renamed or taken off stays as they left it, and a
ticket that somebody has moved since stays where they put it. Each change names the version of the ticket that was read. If anybody was
there in between, Colophon refuses it, and all is read again.

What is about to be written is noted before it goes out. So after a break nothing stands there twice: what has arrived is found there word
for word. What doesn't get through is tried again, and after an hour whoever leads the project hears of it once."""

import json
import os
import re
import sys
import time
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Final

from harness_core import (
    colophon_tickets,
    desk,
    files,
    leak,
    migration_view,
    neighbours_list,
    older,
    paths,
    pieces,
    threads,
    ticket_back,
    ticket_facts,
    ticket_marks,
    ticket_of,
    ticket_shows,
    ticket_starts,
    who_hears,
)
from harness_core.colophon_tickets import TicketCallError
from harness_core.errors import HarnessError
from harness_core.leak.review import WorkspaceScan
from harness_core.neighbours import Row
from harness_core.pieces import _pages  # pyright: ignore[reportPrivateUsage]
from harness_core.threads import Address
from harness_core.ticket_shows import (  # fmt: skip
    BACK,
    FIELDS,
    GOOD,
    LIVE,
    READ,
    WAITS,
    Facts,
    Point,
    Want,
)

CALM_S: Final = 1800
"""A step that is ticked or a word of an agent waits so long, so that a ticket isn't written again every minute. That somebody begins, is
stuck, has finished or was read goes out at once."""
FIRST_S: Final = 60
LONGEST_S: Final = 3600
"""So long at most until the next try, and after so long somebody hears that nothing arrives."""
_PROJECTS_S: Final = 3600
_READS_S: Final = 3600
"""So long Colophon is asked again for the words of a person that it doesn't show."""
TRIES: Final = 4
_ALIKE: Final = 0.6
"""A step whose words are so much the same is the same one, said a bit differently."""
AGENT: Final = "harness-tickets"
_NAMED: Final = 'provider="harness",session="{}",name="{}"'
"""How Colophon names whoever has made a change, in the history of a ticket and as the one who works on it."""
_ITSELF: Final = "Written by itself"
_HIDDEN: Final = "One sentence is left out here, because it has something private in it"  # fmt: skip
_OUTCOMES: Final = (("read by", "reviewed", "review"), ("live", "deployed", "released"))
"""The two outcomes that a project can ask of each ticket and that the program can see for itself."""
_REVIEW: Final = ("review", "reader", "reading")
_LANDED: Final = ("landed", "merged", "ready to")
BROKEN: Final = (HarnessError, *neighbours_list.ODD)
"""What can come of one ticket, and must stop none of the others."""
_PLACE, _OF, _FEED, _HEARD, _WORDS, _STARTS = "\tplace", "\tof", "\tfeed", "\theard", "\twords", "\tstarts"  # fmt: skip
PART: Final = "tickets"
FAULTS: Final = "\tfaults"
"""What `older_board` keeps here, and what every machine is told of it."""


def store(state: Path) -> Path:
    return state / "tickets" / "writer.sqlite3"


def kept(state: Path, *only: str) -> Row:
    """What was written last, all of it or only these entries. It is many megabytes. A damaged entry counts as forgotten: how its ticket stands
    is read again then."""
    ask = "SELECT name, said FROM kept WHERE json_valid(said) AND json_type(said) = 'object'"
    if only:
        ask += " AND name IN (SELECT value FROM json_each(?))"
    with migration_view.opened(store(state), 0.25) as db:
        rows = db.execute(ask, (json.dumps(only),) if only else ()).fetchall() if db else []  # fmt: skip
    return {name: json.loads(said) for name, said in rows}


def keeps(state: Path, rows: Mapping[str, Row], now: float) -> None:
    with migration_view.writing(state, store(state)) as db:
        neighbours_list.keep_all(db, now, dict(rows))


def left_alone(state: Path, project: str, alone: bool, now: float) -> None:
    """A project whose lead wants to look at it first, or whose tickets nobody but people may write. It stands here until it is taken
    back."""
    files.ensure_private_dir(store(state).parent, base=state)
    with files.exclusive_lock(store(state).with_suffix(".lock"), timeout_s=30):
        place: Row = kept(state, _PLACE).get(_PLACE, {})
        before: list[str] = place.get("alone", [])
        names = {*before} - {project} | ({project} if alone else set[str]())
        keeps(state, {_PLACE: {**place, "alone": sorted(names)}}, now)


def writes(state: Path, world: desk.World) -> bool:
    """Whether it is the turn of this machine."""
    return bool(world.here) and older.turn(state, world)[0] == world.here


def turn(state: Path, world: desk.World, now: float) -> bool:
    """The same, noted for all machines. One that begins has the next number and reads all tickets anew: another may have written since it
    did. If nobody can say here whose turn it is, nothing is written, and what is noted stays."""
    whose, highest = older.turn(state, world)
    if whose is None or not world.here:
        return False
    row: Row = kept(state, FAULTS).get(FAULTS, {})
    has, mine = int(row.get("turn") or 0), whose == world.here
    if mine and (not has or has < highest):
        keeps(state, {FAULTS: {**row, "turn": highest + 1, "asked": 0}}, now)
    elif has and not mine:
        keeps(state, {FAULTS: {**row, "turn": 0}}, now)
    return mine


def prepares(config: paths.HarnessPaths) -> None:
    """The conversation and the agent of whoever has started this process aren't those of what it writes."""
    os.environ.pop("COLOPHON_CONVERSATION", None)
    os.environ["COLOPHON_AGENT"] = _NAMED.format(AGENT, _ITSELF)
    os.environ["PATH"] = f"{config.home / '.local/bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}"  # fmt: skip
    files.ensure_private_dir(store(config.state).parent, base=config.state)


def with_starts(config: paths.HarnessPaths, does: Callable[[ticket_starts.Starts], str]) -> str:  # fmt: skip
    """Let somebody see or change the tickets that start an agent, while the program itself waits. Returns what they say."""
    prepares(config)
    with files.exclusive_lock(store(config.state).with_suffix(".lock"), timeout_s=60):
        return does(Run(config, time.time()).starts)


def cursor(state: Path, anew: bool = False) -> str:
    """Up to where the changes in Colophon are known. `anew` forgets it."""
    if not anew:
        return str(kept(state, _FEED).get(_FEED, {}).get("next", ""))
    keeps(state, {_FEED: {}}, 0)
    return ""


def bring(config: paths.HarnessPaths, now: float, only: Collection[str] = (), pages: list[Row] | None = None) -> dict[str, str]:  # fmt: skip
    """Bring every ticket up to date that differs, or only those of these projects, and hand on what people have written: `pages` are
    what Colophon has told since the last time, and what was heard goes out of them. Returns what was written, for whoever wants to see it."""
    prepares(config)
    try:
        with files.exclusive_lock(store(config.state).with_suffix(".lock"), timeout_s=60 if pages else 0):  # fmt: skip
            world = desk.world(config.state, threads.machine())
            if not turn(config.state, world, now):
                return {}
            run = Run(config, now, world)
            run.hears(pages or ())
            if pages:
                pages.clear()
            return run.all(only)
    except HarnessError as exc:
        if exc.code != "state_lock_busy":
            raise
        return {}


class Run:
    """One run over the tickets of all projects."""

    def __init__(self, config: paths.HarnessPaths, now: float, world: desk.World | None = None) -> None:  # fmt: skip
        self.config, self.state, self.now = config, config.state, now
        self.world = world or desk.world(config.state, threads.machine())
        self.kept = kept(config.state)
        self.place: Row = self.kept.setdefault(_PLACE, {})
        self.rules: dict[Path, leak.Ruleset] = {}
        self.repos = older.repositories(config.state)
        self.wrote: dict[str, str] = {}
        self.touched: set[str] = set()
        """The tickets that somebody else has changed since the last time."""
        self.starts = ticket_starts.Starts(config, self.world, self.place, self.kept.setdefault(_STARTS, {}), now, lambda: self.save(_STARTS, _PLACE), self._clean_for)  # fmt: skip

    def _clean_for(self, key: str, text: str) -> str:
        known: Row = self.kept.get(key, {})
        return self.clean(known if known.get("repos") else {"repos": self.starts.repos(key.rpartition("-")[0])}, text)  # fmt: skip

    def save(self, *names: str) -> None:
        keeps(self.state, {name: self.kept[name] for name in names}, self.now)

    def projects(self) -> set[str]:
        """The projects that Colophon has, but for those that somebody has asked to leave alone. Every machine hears of them, so that it
        knows a ticket from a word that only looks like one."""
        if not 0 <= self.now - self.place.get("asked", 0) < _PROJECTS_S:
            with suppress(HarnessError):
                self.place["projects"] = [one["key"] for one in colophon_tickets.list_projects()]  # fmt: skip
                who: Row = colophon_tickets.call(["whoami", "--json"])
                person: Row = who.get("person") or {}
                self.place["user"] = person.get("id", "")
                self.place["asked"] = self.now
                ticket_of.knows(self.state, self.place["projects"], self.now)
                self.save(_PLACE)
        return {*self.place.get("projects", ())} - {*self.place.get("alone", ())}

    def hears(self, pages: Sequence[Row]) -> None:
        """Keep each change of a person before Colophon is told that it was heard. So none is lost if the program ends just now. What they have
        written in it is asked for afterwards (`reads`), so nothing that Colophon doesn't show holds up what comes behind it."""
        heard: Row = self.kept.setdefault(_HEARD, {})
        for page in pages:
            for change in page.get("changes") or ():
                try:
                    self.hear(change, heard)
                except neighbours_list.ODD as exc:
                    print(f"A change was left out. {reason(exc)}", file=sys.stderr, flush=True)  # fmt: skip
            self.kept[_FEED] = {"next": page["next"]}
            self.save(_HEARD, _FEED)

    def hear(self, change: Row, heard: Row) -> None:
        issue: Row = change.get("issue") or {}
        name, key = f"{change['id']}", str(issue.get("key"))
        mine: Row = self.kept.get(key, {})
        if not _by_us(change):
            self.touched.add(key)
        if change["kind"] == "deleted":
            for one in [one for one in heard if heard[one]["issue"].get("key") == key]:
                del heard[one]
            if mine:
                mine["gone"] = True
                self.save(key)
        if mine.get("open") and not _by_us(change):
            mine["again"] = True
        self.starts.hears(change)
        if change.get("via") == ticket_back.SCREEN and issue and name not in self.kept.get(_WORDS, {}):  # fmt: skip
            heard[name] = {**change, "late": colophon_tickets.ticket_time(change["at"]) + _READS_S}  # fmt: skip

    def reads(self) -> None:
        """Ask Colophon what people have written in the changes that were heard. What it doesn't show is asked for again, one of these with
        each look, the one with the fewest tries first. After an hour whoever works there hears that there is something."""
        heard: Row = self.kept.get(_HEARD, {})
        if not heard:
            return
        words: Row = self.kept.setdefault(_WORDS, {})
        for name, change in sorted(heard.items(), key=lambda one: one[1].get("tries", 0)):  # fmt: skip
            late = self.now > change["late"]
            try:
                said = ticket_back.heard(change, self.projects(), self.place.get("user", ""), late=late)  # fmt: skip
            except BROKEN as exc:
                change["tries"] = change.get("tries", 0) + 1
                if unreachable(exc) or change["tries"] > 1:
                    break
                continue
            if said:
                words[name] = said
            del heard[name]
        self.save(_HEARD, _WORDS)

    def working(self, facts: Mapping[str, Facts]) -> dict[str, list[Address]]:
        """Who works on each ticket now."""
        return {key: its_ for key, its in facts.items() if (its_ := [one.address for one in its.who if one.state and one.state != ticket_shows.ELSEWHERE and one.address not in self.world.done])}  # fmt: skip

    def back(self, who: Mapping[str, list[Address]]) -> None:
        """One step further with what people have said, and with what they want to start."""
        self.reads()
        words: Row = self.kept.setdefault(_WORDS, {})
        if not words:
            return
        many = len(words)
        self.starts.takes(words)
        if len(words) != many:
            self.save(_WORDS)
        places = {key: self.kept.get(key, {}).get("repos", ()) for key in {one["key"] for one in words.values()}}  # fmt: skip
        if ticket_back.goes(self.state, self.world, words, who, places, self.now):
            self.save(_WORDS)

    def wanted(self, facts: Mapping[str, Facts], projects: Collection[str]) -> dict[str, Want]:  # fmt: skip
        """The tickets that a person has set to start and on which nobody works yet."""
        found: dict[str, Want] = {}
        for one in self.kept.get(_WORDS, {}).values():
            key = one["key"]
            if one["wanted"] and not any(who.since > one["at"] for who in (facts[key].who if key in facts else ())) and key.rpartition("-")[0] in projects:  # fmt: skip
                found[key] = ticket_shows.wanted(one["at"], one.get("answer", ""), bool(one.get("lead")))  # fmt: skip
        return found

    def all(self, only: Collection[str]) -> dict[str, str]:
        """One look at all that has happened. What a person waits for comes before the faults, and if those can't be brought,
        what happens to the work is said all the same. Where a thread can't be seen right now, what stands there is truer than
        what could be said. If one isn't taken for a reason that isn't its own, the others wait as well."""
        projects = self.projects() & {*only} if only else self.projects()
        of = self.kept[_OF] = ticket_facts.remembers(self.world, self.kept.get(_OF, {}))
        facts = ticket_facts.gather(self.state, self.world, of, self.kept, self.now)
        pauses = {key.rpartition("-")[0]: [*its.pause] for key, its in facts.items() if its.pause}  # fmt: skip
        if pauses != self.kept.get(ticket_facts.PAUSES, {}):
            self.kept[ticket_facts.PAUSES] = pauses
            self.save(ticket_facts.PAUSES)
        who = self.working(facts)
        who |= {key: its for key, its in self.starts.who().items() if key not in who}
        self.back(who)
        self.place["repos_of"] = ticket_starts.leaves(self.kept)
        self.starts.goes(facts, pauses.keys())
        if not only:
            from harness_core import older_board

            try:
                older_board.bring(self, who)
            except BROKEN as exc:
                self.kept.setdefault(FAULTS, {})["trouble"] = reason(exc)
                self.save(FAULTS)
        begins = {key: want for key, want in self.starts.shows(facts).items() if key.rpartition("-")[0] in projects}  # fmt: skip
        wanted = {**self.wanted(facts, projects), **begins}
        away = ""
        for key in [*facts, *(wanted.keys() - facts.keys())]:
            if key.rpartition("-")[0] not in projects:
                continue
            mine: Row = self.kept.setdefault(key, {})
            if mine.get("gone"):
                continue
            its = facts.get(key) or Facts(key, ())
            if its.unseen and key not in wanted:
                continue
            self.remembers(mine, its)
            want = wanted.get(key) or ticket_shows.shows(its, self.now)
            if not _due(mine, want, self.now, self.answers(key, its, mine)):
                continue
            why = away
            if not away:
                try:
                    self.ticket(key, mine, its, wanted.get(key))
                    mine |= {"soon": want.soon, "all": want.all_, "at": self.now}
                    for name in ("tries", "next", "failed", "why", "again"):
                        mine.pop(name, None)
                except BROKEN as exc:
                    why = reason(exc)
                    away = why if unreachable(exc) else ""
            if why:
                self.fails(mine, why)
            self.save(key)
        self.save(_OF, ticket_facts.RUNS)
        self.tells()
        return self.wrote

    def remembers(self, mine: Row, its: Facts) -> None:
        handed = ticket_facts.noted(its.handed)
        if handed:
            mine["handed"] = handed
        if repos := ticket_facts.places(self.world, its):
            mine["repos"] = repos
        if its.live:
            mine["live"] = [its.live, its.version]
        else:
            mine.pop("live", None)

    def fails(self, mine: Row, why: str) -> None:
        """When there is a next try. At the moment when somebody hears of it there is one too."""
        tries = mine["tries"] = mine.get("tries", 0) + 1
        since = mine.setdefault("failed", self.now)
        mine["next"] = self.now + min(FIRST_S * 2 ** min(tries - 1, 6), LONGEST_S)
        if self.now < since + LONGEST_S:
            mine["next"] = min(mine["next"], since + LONGEST_S)
        mine["why"] = why

    def tells(self) -> None:
        """Whoever leads a project hears once which of its tickets don't take what has happened, and that is over when all has
        arrived."""
        late: dict[str, list[str]] = {}
        kept = {key: mine for key, mine in self.kept.items() if ticket_of.KEY.fullmatch(key) and not mine.get("gone") and not mine.get("why", "").startswith("No issue ")}  # fmt: skip
        kept |= {key: mine for key, mine in self.kept.get(FAULTS, {}).get("bad", {}).items() if "failed" in mine}  # fmt: skip
        for key, mine in kept.items():
            if mine.get("failed", self.now) <= self.now - LONGEST_S:
                late.setdefault(key.rpartition("-")[0] or key, []).append(key)
        told: Row = self.place.setdefault("told", {})
        for project in {*late, *told}:
            keys = sorted(late.get(project, ()))
            why = f"For more than an hour what happens hasn't reached {', '.join(keys[:5])}{f' and {len(keys) - 5} more' * (len(keys) > 5)}: {kept[keys[0]].get('why', '')}" if keys else ""  # fmt: skip
            if keys == told.get(project, []):
                continue
            place = next((self.repos[repo] for key in keys for repo in kept[key].get("repos", ()) if repo in self.repos), None)  # fmt: skip
            if who_hears.matter(self.state, f"{PART}:{project}", f"TICKETS {project}", why[: desk.LETTERS], folder=place):  # fmt: skip
                told[project] = keys
            if not told.get(project):
                told.pop(project, None)
        self.save(_PLACE)

    def clean(self, mine: Row, text: str) -> str:
        """The same text without each sentence that may not leave. What stands in its place says no more than that."""
        if not text or not self.private(mine, text):
            return text
        out: list[str] = []
        for line in text.split("\n"):
            parts = [_HIDDEN if self.private(mine, part) else part.removesuffix(".") for part in line.split(". ")]  # fmt: skip
            said = ". ".join(dict.fromkeys(parts))
            out.append(f"{said}." if line.endswith(".") or parts[-1] == _HIDDEN else said)  # fmt: skip
        said = "\n".join(dict.fromkeys(out))
        return f"{_HIDDEN}." if self.private(mine, said) else said

    def private(self, mine: Row, text: str) -> bool:
        at = next((self.repos[repo] for repo in mine.get("repos", ()) if repo in self.repos), self.config.home)  # fmt: skip
        if at not in self.rules:
            self.rules[at] = WorkspaceScan(self.config).ruleset(at)
        try:
            colophon_tickets.ensure_no_leaks([("text", text)], self.rules[at])
        except HarnessError as exc:
            if exc.code != "work_leak_detected":
                raise
            return True
        return False

    def answers(self, key: str, its: Facts, mine: Row) -> bool:
        """Whether somebody has said something since a person wrote there, and it doesn't stand there yet."""
        asked = max((one["at"] for one in self.kept.get(_WORDS, {}).values() if one["key"] == key), default=0.0)  # fmt: skip
        said = its.said.when if its.said else 0.0
        return 0 < asked < said and mine.get("at", 0) < said

    def ticket(self, key: str, mine: Row, its: Facts, wanted: Want | None) -> None:
        """Read what is there, and write what differs. If somebody was there in between, all of it once more. On a closed one
        Colophon takes nothing more, and whoever has closed it knows why."""
        for number in range(TRIES):
            there = There(key)
            if there.row.get("status_category") == "done":
                mine.pop("sending", None)
                return
            try:
                self.step(key, mine, its, there, wanted)
                return
            except TicketCallError:
                if number == TRIES - 1 or There(key).version == there.version:
                    raise
                mine["met"] = mine.get("met", 0) + 1

    def step(self, key: str, mine: Row, its: Facts, there: There, wanted: Want | None) -> None:  # fmt: skip
        """What differs, in the order in which Colophon takes it. A step that somebody has ticked here is done, whatever the
        record of the agent says. The words come last, because Colophon warns of those that are older than the ticket, but
        before it is closed, for then it takes none any more."""
        self.settles(mine, there)
        done = {one["id"] for one in there.items if one["state"] == "done"}
        its = its._replace(steps=[(text, ticked or mine.get("points", {}).get(f"step:{text}", {}).get("id") in done) for text, ticked in its.steps])  # fmt: skip
        ours = {one["id"] for one in mine.get("points", {}).values() if not one.get("theirs")}  # fmt: skip
        ticks, open_ = outcomes(there.items, its, ours)
        want = wanted or ticket_shows.shows(its._replace(left=open_), self.now)
        self.points(key, mine, want, there, ticks)
        self.worker(key, mine, want, there)
        step = target(there.row, want.stage, not open_)
        ends = bool(step) and step["to_category"] == "done"
        if step and not ends:
            self.moves(key, mine, want, there, step)
        self.context(key, mine, want, there)
        if step and ends:
            self.moves(key, mine, want, there, step)
        mine["open"] = want.stage == LIVE and not (step and ends)

    def settles(self, mine: Row, there: There) -> None:
        """Whose each word is. What was on its way when the program ended has arrived if it stands there word for word. If this
        machine has never written here and somebody else's program has, its own changes say which words were its."""
        sending: Row = mine.pop("sending", {})
        ours: dict[str, list[str]] = {name: [text] if (text := mine.get("fields", {}).get(name)) else [] for name in FIELDS}  # fmt: skip
        for name, text in sending.get("fields", {}).items():
            ours[name].append(text or "")
        if "fields" not in mine and any(ticket_shows.SIGN in (there.context.get(name) or "") for name in FIELDS):  # fmt: skip
            versions = {one["version"] for one in there.past() if _by_us(one)}
            for name in FIELDS:
                ours[name] += [ticket_shows.signed_part(one["context"].get(name) or "") for one in there.contexts if one["issue_version"] in versions and one.get("context")]  # fmt: skip
        there.fields = {name: ticket_shows.apart(there.context.get(name) or "", ours[name]) for name in FIELDS}  # fmt: skip
        there.sent = {
            one["id"]: one for one in sending.get("points", ()) if "id" in one
        }

    def sends(self, key: str, mine: Row, what: Row, args: Sequence[str], there: There, said: Any = None) -> Row:  # fmt: skip
        """One change. It is noted first, and it goes only to the version that was read."""
        mine["sending"] = what
        self.save(key)
        row: Row = colophon_tickets.call([*args, "--if-version", str(there.version)], stdin="" if said is None else json.dumps(said))  # fmt: skip
        there.version = int(row.get("issue_version") or row["version"])
        mine["writes"] = mine.get("writes", 0) + 1
        self.wrote[key] = f"{self.wrote.get(key, '')} {args[0]} {args[1]}".strip()
        return row

    def context(self, key: str, mine: Row, want: Want, there: There) -> None:
        """The words of the ticket and its links. Colophon refuses a whole batch without naming the bad pin. A ticket has only a
        handful, so each is tried once to save the good ones. A site that was made anew gives the pin a different ID, so a
        refusal ends only when the same walk has linked this outcome at the new site."""
        new: dict[str, str | None] = {}
        blocks: dict[str, str] = {}
        for name in FIELDS:
            text = self.clean(mine, want.fields[name])
            old, theirs = there.fields[name]
            if old.rpartition(f"\n{ticket_shows.SIGN}")[0] == text:
                blocks[name] = old
                continue
            blocks[name] = ticket_shows.signed(text, self.now)
            new[name] = ticket_shows.together(blocks[name], theirs) or None

        def update(pending: Row, body: Row) -> None:
            version = there.version
            args = ["context", "update", key, "--file", "-"]
            receipt = self.sends(key, mine, pending, args, there, body)
            changed = receipt.get("changed")
            if (
                receipt.get("key") != key
                or type(changed) is not bool
                or receipt.get("issue_version") != version + int(changed)
                or receipt.get("ids") != pending.get("artifacts", [])
            ):
                raise HarnessError("colophon_answer_unreadable")

        if new:
            update({"fields": {name: blocks[name] for name in new}}, {"context": new})
            mine.pop("sending", None)
            mine["fields"] = blocks
            self.save(key)

        def link(batch: list[Row]) -> str:
            """Only a definite refusal of an obsolete pin permits a different write."""
            ids = [p["id"] for p in batch]
            try:
                update({"artifacts": ids}, {"artifacts": batch})
            except TicketCallError as exc:
                if exc.reason in (
                    "No accessible artifact at this version and path.",
                    "This output was unlinked. Choose the file again.",
                    "Link a different site or file path as a new artifact.",
                ):
                    return exc.reason
                raise
            return ""

        outputs, pages = self.outputs(key, mine, want, there)
        if outputs and (refusal := link(outputs)):
            names = {p.get("id", name): name for name, p in pages.items()}
            for pin in outputs:
                name = names[pin["id"]]
                why = refusal if len(outputs) == 1 else link([pin])
                if why:
                    pages[name] = {
                        **pages[name],
                        "there": False,
                        "refused": why,
                        "refused_version": pin["version_id"],
                        "outcome": pin.get("work_id"),
                        "off": why.startswith("This output was unlinked."),
                    }
                mine.setdefault("pages", {})[name] = pages[name]
                mine.pop("sending", None)
                self.save(key)
        linked: dict[str, float] = {}
        for page in pages.values():
            if page.get("there") and (target := page.get("target")):
                linked[target] = max(linked.get(target, 0), page["reported"])
        for name, page in pages.items():
            if (
                page.get("refused")
                and page.get("target") in linked
                and linked[page["target"]] > page["reported"]
            ):
                pages[name] = {
                    "at": page["at"],
                    "there": False,
                    "off": page.get("off", False),
                }
        mine.pop("sending", None)
        mine["fields"], mine["pages"] = blocks, pages
        self.save(key)

    def outputs(self, key: str, mine: Row, want: Want, there: There) -> tuple[list[Row], dict[str, Row]]:  # fmt: skip
        """The pages that were published for this ticket, for the list of what came out of it, and what is known of each then. A link
        that Colophon doesn't know isn't one of ours, and is asked for only once. One that somebody has taken off stays off. A
        walk has already read back the exact site and version, so its outcome never goes by today's address. A stale report can
        name the earlier, now unlinked ID. `there` has the first page, so a previous pin outside it may still be there. “Use
        version” keeps the purpose: seeing this declaration is enough to know that it arrived, whatever version the person chose
        afterwards. Distinct sites are compared by our clock, and the publisher's own time identifies a local retry. Where
        another writer linked an older declaration after the publisher's snapshot, there is no duplicate, and no build is
        claimed under a different ID. A new writer has no local record: Colophon dates the last choice of version, which can be
        newer than our first report."""
        known: dict[str, Row] = dict(mine.get("pages", {}))
        stands = {one["id"]: one for one in there.outputs}
        ops: list[Row] = []
        current: dict[str, tuple[float, Row]] = {}
        latest: dict[tuple[str, str], tuple[float, float, str, Row]] = {}
        words_now = {one["id"]: neighbours_list.digest(one["title"]) for one in there.items if one["kind"] == "criterion" and not one.get("origin")}  # fmt: skip
        for shift, told in self.world.tickets.values():
            for version, walk in told.get("walks", {}).get(key, {}).items():
                link, at = walk["link"], walk["at"] + shift
                if link not in current or at > current[link][0]:
                    current[link] = (
                        at,
                        {**walk, "version_id": version, "path": "index.html"},
                    )
                for outcome, (v, words, when) in walk["shows"].items():
                    if v > there.version or words_now.get(outcome) != words:
                        continue
                    pair = walk["site_id"], outcome
                    if pair not in latest or when + shift > latest[pair][0]:
                        first = walk.get("pins", {}).get(outcome, "")
                        pin = ticket_of.walk_pin(
                            key,
                            walk["site_id"],
                            version,
                            outcome,
                            v,
                            when,
                            first,
                            published_at=walk.get("published_at"),
                        )
                        latest[pair] = when + shift, when, link, pin
        shown = {row[3]["id"]: row for row in latest.values()}

        def issued(link: str, at: float) -> float:
            """Only choosing between reports uses the clock correction. A declaration stays the same on every machine, even as
            that estimate changes."""
            return (
                current[link][1]["at"]
                if link in current and current[link][0] >= at
                else at
            )

        stamp = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d"
        form = re.compile(
            rf"Walk for {key} at ticket version ([1-9][0-9]*), named ({stamp}\.\d{{6}}) UTC\."
            rf"(?: Page published {stamp}(?:\.\d{{6}})? UTC\.)?",
            re.ASCII,
        )

        def declaration(purpose: str) -> tuple[int, str] | None:
            match = form.fullmatch(purpose)
            return (int(match[1]), match[2]) if match else None

        general = {link: str(uuid.uuid5(uuid.NAMESPACE_URL, f"harness ticket\n{key}\n{link}")) for link, _ in want.pages}  # fmt: skip
        changes = [(i, i, when) for i, (_, when, _, _) in shown.items()]
        changes += [(link, general[link], issued(link, at)) for link, at in want.pages]
        if stands and any(i not in stands and (k not in known or known[k]["at"] != at and not known[k].get("off")) for k, i, at in changes):  # fmt: skip
            rows, _ = _pages("context", "view", key, "--issue-version", str(there.version), of="artifacts")  # fmt: skip
            stands = {one["id"]: one for one in rows}
        linked = {(p.get("site_id"), p.get("work_id")) for p in stands.values() if p.get("path") == "index.html" and declaration(p.get("purpose") or "")}  # fmt: skip
        for id_, (reported, at, link, pin) in shown.items():
            last, here = known.get(id_), stands.get(id_)
            if last and last.get("off"):
                continue
            if here and here.get("work_id") != pin["work_id"]:
                continue
            origin = {
                "target": neighbours_list.digest([link, pin["work_id"]]),
                "reported": reported,
            }
            applied = {"at": at, "there": True, **origin}
            before = declaration(here.get("purpose") or "") if here else None
            after = declaration(pin["purpose"])
            if before and before == after:
                known[id_] = applied
                continue
            if last and last["at"] == at:
                if (
                    last.get("refused")
                    and last.get("refused_version") == pin["version_id"]
                ):
                    known[id_] = {**last, **origin}
                continue
            if last and last["there"] and not here:
                known[id_] = {**last, "at": at, "there": False, "off": True}
                continue
            if not here and (pin["site_id"], pin["work_id"]) in linked:
                known[id_] = dict(
                    origin,
                    at=at,
                    there=False,
                    outcome=pin["work_id"],
                    refused_version=pin["version_id"],
                    refused="Another walk link appeared for this outcome. Check it before publishing a new version.",
                )
                continue
            if here and (not before or not after or before >= after):
                continue
            ops.append(pin)
            known[id_] = applied
        for link, at in want.pages:
            last = known.get(link)
            id_ = general[link]
            when = issued(link, at)
            if stands.get(id_, {}).get("work_id"):
                continue
            if last and (
                last.get("off")
                or last["at"] >= when
                or (last["there"] and id_ not in stands)
            ):
                continue
            if link in current and current[link][0] >= at:
                _, page = current[link]
                if page["named"] and id_ not in stands:
                    known[link] = {"at": when, "there": False}
                    continue
            else:
                page = _page(key, link)
            known[link] = {"at": when, "there": bool(page), "id": id_}
            here = stands.get(id_)
            if page and (not here or here.get("version_id") != page["version_id"]):
                published = page.get("published_at")
                if not last and here and here.get("site_id") == page["site_id"]:
                    chosen = _page_time(here.get("added_at"))
                    if chosen is None or chosen >= when:
                        continue
                date = (
                    f" on {ticket_shows.clock(published)}"
                    if published is not None
                    else ""
                )
                who = f" by {want.name}" if want.name else ""
                purpose = self.clean(mine, f"Published{date}{who}.")
                ops.append({"id": id_, **{name: page[name] for name in ("site_id", "version_id", "path")}, "purpose": purpose})  # fmt: skip
        return ops, known

    def points(self, key: str, mine: Row, want: Want, there: There, ticks: Sequence[Row]) -> None:  # fmt: skip
        """The steps and findings as lines of the ticket, and the outcomes that the program can see for itself. A step that
        stands there already is that step, whoever has written it, also when this machine has never seen the ticket. It gets its
        tick, but it is never taken off. One that somebody has taken off stays off. Nobody ticks the open ones of a ticket that
        is live, and Colophon closes none with an open step, so they go."""
        known: dict[str, Row] = mine.setdefault("points", {})
        items = {one["id"]: one for one in there.items}
        titles = {one["title"]: one["id"] for one in there.items if one["kind"] == "todo"} if not known else {}  # fmt: skip
        _same(known, want.points)
        ops: list[Row] = []
        for one in want.points:
            last = known.get(one.key)
            own = str(
                uuid.uuid5(uuid.NAMESPACE_URL, f"harness ticket\n{key}\n{one.key}")
            )
            id_ = last["id"] if last else titles.get(self.clean(mine, one.title), own)
            stands = items.get(id_)
            if last and not stands and id_ not in there.sent:
                last["off"] = True
            if last and last.get("off"):
                continue
            row = ticket_shows.row(one)
            row |= {"title": self.clean(mine, row["title"]), "note": self.clean(mine, row["note"] or "") or None}  # fmt: skip
            op: Row = {name: value for name, value in row.items() if not stands or _free(name, value, stands, last, there.sent.get(id_))}  # fmt: skip
            if op:
                ops.append({"id": id_, "kind": "todo", **op})
            theirs = (
                last.get("theirs", False) if last else stands is not None and id_ != own
            )
            known[one.key] = {"id": id_, "theirs": theirs, **{name: op.get(name, (last or stands or row).get(name)) for name in row}}  # fmt: skip
        wanted = {one.key for one in want.points}
        gone = [name for name, last in known.items() if name.startswith("step:") and name not in wanted and not last.get("off")] if any(name.startswith("step:") for name in wanted) else []  # fmt: skip
        if want.stage == LIVE:
            gone += [one.key for one in want.points if not one.done and not known.get(one.key, {}).get("off")]  # fmt: skip
            ops = [op for op in ops if op["id"] not in {known[name]["id"] for name in gone} or op["id"] in items]  # fmt: skip
        for name in gone:
            stands = items.get(known[name]["id"])
            if stands and stands["state"] == "open" and not known[name].get("theirs"):
                ops = [op for op in ops if op["id"] != stands["id"]]
                ops.append({"id": stands["id"], "remove": True})
            known[name]["off"] = True
        ops += ticks
        if ops:
            self.sends(key, mine, {"points": ops}, ["work", "update", key, "--file", "-"], there, ops)  # fmt: skip
        mine.pop("sending", None)
        self.save(key)

    def worker(self, key: str, mine: Row, want: Want, there: There) -> None:
        """Whose conversation it is, with a link that opens it. One that a person or an agent has named itself stays. Colophon
        shows whoever names the conversation as the one who works there, so this one change is made in the agent's name. A
        workspace that takes no conversations is sent none for a day."""
        talk = self.talk(want.worker)
        held = ticket_marks.holder(there.row)
        if not talk or held == talk or want.stage == LIVE:
            return
        if held and held["kind"] == "t3" and held != mine.get("worker"):
            return
        if self.place.get("silent", 0) > self.now - 86_400:
            return
        name = (
            re.sub(r'[^ -~]|["\\\\]', "", self.clean(mine, want.name))[:80]
            or "An agent"
        )
        os.environ["COLOPHON_AGENT"] = _NAMED.format(f"{AGENT}/{key}", name)
        try:
            self.sends(key, mine, {"worker": talk}, ["issue", "edit", key, "--working-in", json.dumps(talk), "--json"], there)  # fmt: skip
        except TicketCallError as exc:
            if "onversation references are off" not in exc.reason:
                raise
            self.place["silent"] = self.now
        finally:
            os.environ["COLOPHON_AGENT"] = _NAMED.format(AGENT, _ITSELF)
        mine.pop("sending", None)
        mine["worker"] = talk
        self.save(key)

    def talk(self, who: Address | None) -> dict[str, str] | None:
        """The conversation of an agent, or else the one in which it is a helper: Colophon doesn't take the number of a child."""
        seen: set[Address] = set()
        while who and who != desk.NOBODY and who not in seen:
            seen.add(who)
            if colophon_tickets.takes_conversation(named := ticket_shows.talk(who)):
                return named
            who = self.world.led.get(who)
        return None

    def moves(self, key: str, mine: Row, want: Want, there: There, step: Row) -> None:
        """Its step in the list of the project. Whoever has moved it since something happened knows more, so then it stays there. The mark for
        an agent is no such place: it is taken up as soon as one is there."""
        for one in there.past() if there.row["status"] != ticket_starts.STEP else ():
            if "status" in (one.get("fields") or ()) and one["version"] > 1:
                if not _by_us(one) and colophon_tickets.ticket_time(one["at"]) >= want.at:  # fmt: skip
                    return
                break
        said: list[str] = []
        if step["to_category"] == "done":
            setup: Row = colophon_tickets.call(["project", "export", key.rpartition("-")[0]])  # fmt: skip
            said = [f"--comment={self.clean(mine, want.comment)}"]
            if kind := comment_kind(setup, step["id"]):
                said += ["--kind", kind]
        self.sends(key, mine, {"moves": step["to"]}, ["issue", "move", key, step["name"], *said, "--json"], there)  # fmt: skip
        mine.pop("sending", None)
        self.save(key)


class There:
    """A ticket as it stands, all of it at one version."""

    def __init__(self, key: str) -> None:
        self.key = key
        for _ in range(TRIES):
            self.row: Row = colophon_tickets.call(["issue", "view", key, "--json"])
            self.version: int = self.row["version"]
            page: Row = colophon_tickets.call(["context", "view", key, "--json"])
            self.items, version = _pages("work", "list", key, of="items")
            if page["issue_version"] == version == self.version:
                break
        else:
            raise TicketCallError("tickets_moved", "Somebody is changing it all the time.")  # fmt: skip
        self.context: Row = page.get("context") or {}
        self.contexts: list[Row] = page.get("history") or []
        self.outputs: list[Row] = page.get("artifacts") or []
        self.fields: dict[str, tuple[str, str]] = {}
        self.sent: dict[str, Row] = {}
        self._past: list[Row] | None = None

    def past(self) -> list[Row]:
        """Its last changes, the newest first."""
        if self._past is None:
            self._past = colophon_tickets.call(["issue", "history", self.key, "--limit", "200", "--json"])  # fmt: skip
        return self._past or []


def _due(mine: Row, want: Want, now: float, answers: bool) -> bool:
    if now < mine.get("next", 0):
        return False
    if (
        answers
        or mine.get("sending")
        or mine.get("again")
        or mine.get("failed")
        or want.soon != mine.get("soon")
    ):
        return True
    return want.all_ != mine.get("all") and now - mine.get("at", 0) >= CALM_S


def _page_time(value: str | None) -> float | None:
    """An offset-aware Colophon timestamp, if this response gives one."""
    try:
        return colophon_tickets.ticket_time(value) if value else None
    except TypeError, ValueError, OverflowError, OSError:
        return None


def _page(key: str, link: str) -> Row | None:
    """Which page of Colophon stands behind a link. None if it is none, or if this machine may not see it."""
    try:
        found: Row = colophon_tickets.call(["context", "targets", key, "--url", link])
    except TicketCallError as exc:
        if unreachable(exc):
            raise
        return None
    page = next(iter(found.get("targets") or ()), None)
    return (
        {**page, "published_at": _page_time(page.get("source_updated_at"))}
        if page
        else None
    )


def _by_us(one: Row) -> bool:
    actor: Row = one.get("actor") or {}
    agent: Row = actor.get("agent") or {}
    return str(agent.get("session") or "").startswith(AGENT)


def _same(known: dict[str, Row], points: Iterable[Point]) -> None:
    """A step that was said a bit differently keeps its line."""
    new = [one.key for one in points if one.key not in known and one.key.startswith("step:")]  # fmt: skip
    there = {one.key for one in points}
    old = [name for name in known if name.startswith("step:") and name not in there]
    for name in new:
        alike = max(old, key=lambda one: SequenceMatcher(None, one, name).ratio(), default="")  # fmt: skip
        if alike and SequenceMatcher(None, alike, name).ratio() >= _ALIKE:
            known[name] = known.pop(alike)
            old.remove(alike)


def _free(name: str, value: object, stands: Row, last: Row | None, sent: Row | None) -> bool:  # fmt: skip
    """Whether the program may write this of a line: it differs, and it stands there as the program has written it."""
    is_ = stands.get(name) or None
    if is_ == (value or None):
        return False
    wrote = [one.get(name) or None for one in (last, sent) if one and name in one]
    return is_ in wrote if wrote else False


def outcomes(items: Sequence[Row], its: Facts, ours: Collection[str] = ()) -> tuple[list[Row], list[str]]:  # fmt: skip
    """What the program can see for itself of what the ticket asks for, and the names of all else that is still open there. `ours` are the
    steps that the program has written."""
    how, at = ticket_shows.stage(its, time.time())
    reading = its.read[-1] if its.read else None
    facts = (
        f"Read{f' by {name}' if (name := ticket_shows.provider(reading.model)) else ''} on {ticket_shows.clock(reading.when)}, and found good." if reading and reading.state == "go" and how in (GOOD, LIVE) else "",
        f"Live since {ticket_shows.clock(at)}." if how == LIVE else "",
    )  # fmt: skip
    ticks: list[Row] = []
    open_: list[str] = []
    for one in items:
        if one["state"] in ("done", "met"):
            continue
        said = one["title"].lower()
        plain = one["kind"] == "criterion" and str(one.get("origin") or "").startswith("type:") and not one.get("human_required") and not one.get("proof_required") and one["state"] == "open"  # fmt: skip
        why = next((fact for words, fact in zip(_OUTCOMES, facts, strict=True) if any(word in said for word in words)), "")  # fmt: skip
        if plain and why:
            ticks.append({"id": one["id"], "state": "met", "note": why})
        elif one["id"] not in ours:
            open_.append(one["title"])
    return ticks, open_


def target(row: Row, stage: str, closes: bool) -> Row | None:
    """The step in its project's own list that says how far it is. None if it is there already, or if that list has no such step."""
    steps: list[Row] = [one for one in row["transitions"] if not one.get("person_only") and {*one.get("checks", ())} <= {"comment_required"}]  # fmt: skip
    here = f"{row['status']}".lower()

    def like(words: Collection[str], one: Row) -> bool:
        return any(word in f"{one['to']} {one['to_name']}".lower() for word in words)

    def first(words: Collection[str]) -> Row | None:
        going = [one for one in steps if one["to_category"] == "in_progress"]
        return next((one for one in going if like(words, one)), None)

    name = str(next((one["to_name"] for one in row["transitions"] if one["to"] == here), here)).lower()  # fmt: skip
    is_ = {kind: any(word in f"{here} {name}" for word in words) for kind, words in ((WAITS, _REVIEW), (GOOD, _LANDED))}  # fmt: skip
    if stage == ticket_shows.MARKED:
        return None
    if stage == LIVE and closes:
        return next((one for one in steps if one.get("outcome") == "completed"), None)
    if stage in (GOOD, LIVE):
        return None if is_[GOOD] else first(_LANDED)
    if stage in (WAITS, READ):
        return None if is_[WAITS] or is_[GOOD] else first(_REVIEW)
    if row["status_category"] == "todo" or (stage == BACK and is_[WAITS]):
        going = [one for one in steps if one["to_category"] == "in_progress" and not like((*_REVIEW, *_LANDED), one)]  # fmt: skip
        return next(iter(going), None)
    return None


def comment_kind(setup: Row, step: str) -> str:
    """The kind of comment that a project asks for with this step of its workflow. Empty if it asks for none."""
    flows: list[Row] = setup["workflows"]
    rules: list[Row] = [rule for flow in flows for one in flow["transitions"] if one["id"] == step for rule in one.get("conditions", ())]  # fmt: skip
    kinds: list[str] = [rule["comment_required"]["kind"] for rule in rules if "kind" in (rule.get("comment_required") or ())]  # fmt: skip
    return kinds[0] if kinds else ""


def unreachable(exc: Exception) -> bool:
    """Whether it isn't about this ticket: the program is missing, nobody is signed in, or Colophon can't be reached."""
    if isinstance(exc, TicketCallError):
        return exc.reason.lower().startswith(("could not reach", "your session", "not signed in"))  # fmt: skip
    return isinstance(exc, HarnessError) and exc.code.startswith("colophon_")


def reason(exc: Exception) -> str:
    if isinstance(exc, TicketCallError):
        return exc.reason or exc.code
    if isinstance(exc, pieces.No):
        return exc.said
    if isinstance(exc, HarnessError):
        return {"colophon_not_installed": "this machine has no ticket program that it may run.", "colophon_timeout": "Colophon hasn't answered in time."}.get(exc.code, f"{exc.code}.")  # fmt: skip
    return f"Colophon's answer isn't as expected ({type(exc).__name__})."
