import json
import os
import re
import sys
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Final

from harness_core import (
    colophon_tickets,
    desk,
    files,
    kept_messages,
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
from harness_core.ticket_shows import (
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
FIRST_S: Final = 60
LONGEST_S: Final = 3600
_PROJECTS_S: Final = 3600
_READS_S: Final = 3600
TRIES: Final = 4
_ALIKE: Final = 0.6
AGENT: Final = "harness-tickets"
_NAMED: Final = 'provider="harness",session="{}",name="{}"'
_ITSELF: Final = "Written by itself"
_HIDDEN: Final = "One sentence is left out here, because it has something private in it"
_OUTCOMES: Final = (("read by", "reviewed", "review"), ("live", "deployed", "released"))
_REVIEW: Final = ("review", "reader", "reading")
_LANDED: Final = ("landed", "merged", "ready to")
BROKEN: Final = (HarnessError, *neighbours_list.ODD)
_PLACE, _OF, _FEED, _HEARD, _WORDS, _STARTS = "\tplace", "\tof", "\tfeed", "\theard", "\twords", "\tstarts"
_PENDING: Final = "\tpending_notices"
PART: Final = "tickets"
FAULTS: Final = "\tfaults"


def store(state: Path) -> Path:
    return state / "tickets" / "writer.sqlite3"


def kept(state: Path, *only: str) -> Row:
    ask = "SELECT name, said FROM kept WHERE json_valid(said) AND json_type(said) = 'object'"
    if only:
        ask += " AND name IN (SELECT value FROM json_each(?))"
    with migration_view.opened(store(state), 0.25) as db:
        rows = db.execute(ask, (json.dumps(only),) if only else ()).fetchall() if db else []
    return {name: json.loads(said) for name, said in rows}


def keeps(state: Path, rows: Mapping[str, Row], now: float) -> None:
    with migration_view.writing(state, store(state)) as db:
        neighbours_list.keep_all(db, now, dict(rows))


def left_alone(state: Path, project: str, alone: bool, now: float) -> None:
    files.ensure_private_dir(store(state).parent, base=state)
    with files.exclusive_lock(store(state).with_suffix(".lock"), timeout_s=30):
        place: Row = kept(state, _PLACE).get(_PLACE, {})
        before: list[str] = place.get("alone", [])
        names = {*before} - {project} | ({project} if alone else set[str]())
        keeps(state, {_PLACE: {**place, "alone": sorted(names)}}, now)


def writes(state: Path, world: desk.World) -> bool:
    return bool(world.here) and older.turn(state, world)[0] == world.here


def turn(state: Path, world: desk.World, now: float) -> bool:
    whose, highest = older.turn(state, world)
    if whose is None or not world.here:
        return False
    row: Row = kept(state, FAULTS).get(FAULTS, {})
    has, mine = int(row.get("turn") or 0), whose == world.here
    if mine and (not has or has < highest):
        keeps(state, {FAULTS: {**row, "turn": highest + 1, "term": uuid.uuid4().hex, "asked": 0}}, now)
    elif not mine and (has or row.get("pending") or row.get("clearing")):
        from harness_core import older_board

        if older_board.handoff(state, world, row, whose, now) or has:
            keeps(state, {FAULTS: {**row, "turn": 0}}, now)
    return mine


def prepares(config: paths.HarnessPaths) -> None:
    os.environ.pop("COLOPHON_CONVERSATION", None)
    os.environ["COLOPHON_AGENT"] = _NAMED.format(AGENT, _ITSELF)
    os.environ["PATH"] = f"{config.home / '.local/bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}"
    files.ensure_private_dir(store(config.state).parent, base=config.state)


def with_starts(config: paths.HarnessPaths, does: Callable[[ticket_starts.Starts], str]) -> str:
    prepares(config)
    with files.exclusive_lock(store(config.state).with_suffix(".lock"), timeout_s=60):
        return does(Run(config, time.time()).starts)


def cursor(state: Path, anew: bool = False) -> str:
    if not anew:
        return str(kept(state, _FEED).get(_FEED, {}).get("next", ""))
    keeps(state, {_FEED: {}}, 0)
    return ""


def bring(config: paths.HarnessPaths, now: float, only: Collection[str] = (), pages: list[Row] | None = None) -> dict[str, str]:
    prepares(config)
    try:
        with files.exclusive_lock(store(config.state).with_suffix(".lock"), timeout_s=60 if pages else 0):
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
    def __init__(self, config: paths.HarnessPaths, now: float, world: desk.World | None = None) -> None:
        self.config, self.state, self.now = config, config.state, now
        self.world = world or desk.world(config.state, threads.machine())
        self.kept = kept(config.state)
        self.place: Row = self.kept.setdefault(_PLACE, {})
        self.rules: dict[Path, leak.Ruleset] = {}
        self.repos = older.repositories(config.state)
        self.wrote: dict[str, str] = {}
        self.touched: set[str] = set()
        self.starts = ticket_starts.Starts(
            config, self.world, self.place, self.kept.setdefault(_STARTS, {}), now, lambda: self.save(_STARTS, _PLACE), self._clean_for, self.kept
        )

    def _clean_for(self, key: str, text: str) -> str:
        known: Row = self.kept.get(key, {})
        return self.clean(known if known.get("repos") else {"repos": self.starts.repos(key.rpartition("-")[0])}, text)

    def save(self, *names: str) -> None:
        keeps(self.state, {name: self.kept[name] for name in names}, self.now)

    def projects(self) -> set[str]:
        if not 0 <= self.now - self.place.get("asked", 0) < _PROJECTS_S:
            with suppress(HarnessError):
                self.place["projects"] = [one["key"] for one in colophon_tickets.list_projects()]
                who: Row = colophon_tickets.call(["whoami", "--json"])
                person: Row = who.get("person") or {}
                self.place["user"] = person.get("id", "")
                self.place["asked"] = self.now
                ticket_of.knows(self.state, self.place["projects"], self.now)
                self.save(_PLACE)
        return {*self.place.get("projects", ())} - {*self.place.get("alone", ())}

    def hears(self, pages: Sequence[Row]) -> None:
        heard: Row = self.kept.setdefault(_HEARD, {})
        for page in pages:
            changes = page.get("changes") or ()
            withdrawn = self.starts.withdrawals(changes)
            for change in changes:
                try:
                    self.hear(change, heard, withdrawn)
                except neighbours_list.ODD as exc:
                    print(f"A change was left out. {reason(exc)}", file=sys.stderr, flush=True)
            self.kept[_FEED] = {"next": page["next"]}
            self.save(_HEARD, _FEED)

    def hear(self, change: Row, heard: Row, withdrawn: Mapping[str, float] | None = None) -> None:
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
        self.starts.hears(change, withdrawn)
        if change.get("via") == ticket_back.SCREEN and issue and name not in self.kept.get(_WORDS, {}):
            heard[name] = {**change, "late": colophon_tickets.ticket_time(change["at"]) + _READS_S}

    def reads(self) -> None:
        heard: Row = self.kept.get(_HEARD, {})
        if not heard:
            return
        words: Row = self.kept.setdefault(_WORDS, {})
        for name, change in sorted(heard.items(), key=lambda one: one[1].get("tries", 0)):
            late = self.now > change["late"]
            try:
                said = ticket_back.heard(change, self.projects(), self.place.get("user", ""), late=late)
            except BROKEN as exc:
                change["tries"] = change.get("tries", 0) + 1
                if unreachable(exc) or change["tries"] > 1:
                    break
                continue
            if said:
                words[name] = said
            del heard[name]

    def working(self, facts: Mapping[str, Facts]) -> dict[str, list[Address]]:
        return {
            key: its_
            for key, its in facts.items()
            if (its_ := [one.address for one in its.who if one.state and one.state != ticket_shows.ELSEWHERE and one.address not in self.world.done])
        }

    def _recipients(
        self, keys: Collection[str], facts: Mapping[str, Facts], working: Mapping[str, list[Address]], started: Mapping[str, list[Address]]
    ) -> dict[str, list[Address]]:
        recipients: dict[str, list[Address]] = {}
        for key in keys:
            known = facts.get(key)
            if key not in started and key not in working and not (known and (known.unseen or known.unconfirmed_writer)):
                continue
            recipients[key] = []
            for who in dict.fromkeys(working.get(key, ())):
                if not self.starts.assigned_at(self.world, key, who):
                    continue
                if key in started and self.world.states.get(who) in threads.RESTS and who != threads.follow(self.world.moves, started[key][0]):
                    continue
                recipients[key].append(who)
            if len(recipients[key]) > 1:
                recipients[key] = [who for who in recipients[key] if self.world.states.get(who) != "completed"]
        return recipients

    def _appointment(self, key: str, target: str) -> list[float] | None:
        prior = self.kept[_OF].get(target, {})
        provisional = set(prior.get("provisional", ()))
        since = self.starts.rows[key]["since"]
        for ticket, at in reversed(prior.get("on", ())):
            if at <= since and at not in provisional:
                return [at, prior.get("shift", 0)] if ticket == key else None
        return None

    def back(self, facts: Mapping[str, Facts], working: Mapping[str, list[Address]], started: Mapping[str, list[Address]]) -> None:
        reading = bool(self.kept.get(_HEARD))
        self.reads()
        words: Row = self.kept.setdefault(_WORDS, {})
        pending: Row = self.kept.setdefault(_PENDING, {})
        waiting = set(pending)
        keys = {one["key"] for group in (words, pending) for one in group.values() if "sent" not in one and not one.get("lead")}
        recipients = self._recipients(keys, facts, working, started)
        appointments: dict[str, list[float] | None] = {}
        changed = False
        for name, one in list(words.items()):
            if "sent" in one or one.get("lead"):
                if pending.pop(name, None):
                    changed = True
                continue
            key = one["key"]
            if name in pending:
                words.pop(name)
                changed = True
                continue
            if one["wanted"] and not one["text"]:
                continue
            plan = self.starts.reply_to(one, recipients.get(key, ()))
            if plan is None:
                continue
            if plan:
                one["for_plan"] = plan
                if key not in appointments:
                    appointments[key] = self._appointment(key, plan["target"]) if "target" in plan else None
                one["appointed"] = appointments[key]
            elif len(group := recipients.get(key, ())) > 1:
                one["audience"] = self._audience(key, group)
            if plan or key in recipients:
                pending[name] = words.pop(name)
                changed = True
        if changed or reading:
            self.kept.setdefault(_HEARD, {})
            self.save(_HEARD, _WORDS, _PENDING)
        if not words and not pending:
            return

        expired = {name for name, one in pending.items() if self.now - one["at"] > ticket_back.OVER_S}
        remaining = words | {name: one for name, one in pending.items() if name not in expired and (name not in waiting or "for_plan" in one)}
        before = set(remaining)
        self.starts.takes(remaining, recipients, self.kept[_OF])
        removed = expired | (before - remaining.keys())
        if removed:
            for name in removed:
                words.pop(name, None)
                pending.pop(name, None)
            self.save(_WORDS, _PENDING)
        self._deliver(pending, words, recipients)

    def _audience(self, key: str, group: Sequence[Address]) -> Row:
        return {
            "start": self.starts.notice_start(key),
            "writers": {neighbours_list.join(who): self.starts.assigned_at(self.world, key, who) for who in group[-3:]},
        }

    def _short_receipts(self, pending: Row, missing: set[str], world: desk.World) -> dict[str, dict[str, str]]:
        candidates: list[tuple[str, str, Address]] = []
        for name, one in pending.items():
            if not (targets := one.get("sending_to")):
                continue
            what = f"{ticket_back.part(one)} {one['text']}"
            for machine, thread in targets:
                who = machine, thread
                full, short = ticket_back.instruction_ids(what, who)
                if full in missing:
                    candidates.append((name, short, who))
        if not candidates:
            return {}
        shorts = {short for _, short, _ in candidates}
        rows = kept_messages._rows(self.state, "thread = '' AND id IN (SELECT value FROM json_each(?))", json.dumps(list(shorts)))  # pyright: ignore[reportPrivateUsage]
        found = {row.id: row for row in rows}
        moves = world.moves
        matched: dict[str, dict[str, str]] = {}
        for name, short, who in candidates:
            row = found.get(short)
            if not row or threads.follow(moves, (row.machine, row.dest)) != threads.follow(moves, who):
                continue
            if row.digest == kept_messages._digest(ticket_back._message(pending[name])):  # pyright: ignore[reportPrivateUsage]
                matched.setdefault(name, {})[short] = row.how
        return matched

    def _receipts(self, pending: Row, words: Row, world: desk.World) -> bool:
        attempts = {name: one["sending"] for name, one in pending.items() if "sending" in one}
        if not attempts:
            return False
        full = {id_ for _, ids in attempts.values() for id_ in ids if len(id_) > 6}
        ways = ticket_back._how(self.state, full)  # pyright: ignore[reportPrivateUsage]
        previous = self._short_receipts(pending, full - ways.keys(), world) if len(ways) < len(full) else {}
        changed = False
        for name, (at, ids) in attempts.items():
            one = pending[name]
            known = {id_: ways[id_][0] for id_ in ids if id_ in ways}
            known.update(previous.get(name, {}))
            if not known:
                if "sent" in one or not 0 <= self.now - at < kept_messages.KEPT_S:
                    continue
            elif arrived := [id_ for id_, how in known.items() if how in (kept_messages.GIVEN, kept_messages.ARRIVED)]:
                one.update(came=self.now, over=True, arrived=arrived, sent=[])
            elif len(known) == len(ids) and all(how in (kept_messages.BACK, kept_messages.CANNOT) for how in known.values()):
                one["sent"] = list(known)
            elif "sent" not in one:
                one["sent"] = list(known)
                changed = True
                continue
            else:
                continue
            del one["sending"]
            one.pop("sending_to", None)
            if "sent" in one:
                words[name] = pending.pop(name)
            changed = True
        return changed

    def _deliver(self, pending: Row, words: Row, recipients: dict[str, list[Address]]) -> None:
        changed = self._receipts(pending, words, self.world)
        places = {key: self.starts.notice_repos(key) for key in {one["key"] for one in words.values() if not one.get("lead")}}
        if ticket_back.goes(self.state, self.world, words, recipients, places, self.now) or changed:
            self.save(_WORDS, _PENDING)

        ready: Row = {}
        for name, one in pending.items():
            key = one["key"]
            group = recipients.get(key, [])
            if "for_plan" in one or "sending" in one or not group:
                continue
            start = self.starts.rows.get(key, {})
            if start.get("stage") == ticket_starts.STOPPED or self.kept.get(key, {}).get("gone"):
                continue
            if "audience" in one:
                if one["audience"] != self._audience(key, group):
                    continue
            elif len(group) != 1:
                continue
            what = f"{ticket_back.part(one)} {one['text']}"
            one["sending_to"] = group[-3:]
            one["sending"] = [min(self.now, one["at"]), [ticket_back.instruction_ids(what, who)[0] for who in group[-3:]]]
            ready[name] = one
        if not ready:
            return
        self.save(_PENDING)

        current = desk.world(self.state, self.world.here)
        keys = self.starts.still_assigned(current, {one["key"] for one in ready.values()}, recipients)
        active = {key for key in keys if all(current.states.get(who) != "completed" for who in recipients[key])}
        for name, one in list(ready.items()):
            if one["key"] not in active:
                del one["sending"], one["sending_to"], ready[name]
        if ready:
            ticket_back.goes(self.state, current, ready, recipients, {}, self.now)
            self._receipts(pending, words, current)
        self.save(_WORDS, _PENDING)

    def wanted(self, facts: Mapping[str, Facts], projects: Collection[str]) -> dict[str, Want]:
        found: dict[str, Want] = {}
        for one in self.kept.get(_WORDS, {}).values():
            key = one["key"]
            if one["wanted"] and not any(who.since > one["at"] for who in (facts[key].who if key in facts else ())) and key.rpartition("-")[0] in projects:
                found[key] = ticket_shows.wanted(one["at"], one.get("answer", ""), bool(one.get("lead")))
        return found

    def all(self, only: Collection[str]) -> dict[str, str]:
        projects = self.projects() & {*only} if only else self.projects()
        of = self.kept[_OF] = ticket_facts.remembers(self.world, self.kept.get(_OF, {}))
        facts = ticket_facts.gather(self.state, self.world, of, self.kept, self.now)
        pauses = {key.rpartition("-")[0]: [*its.pause] for key, its in facts.items() if its.pause}
        if pauses != self.kept.get(ticket_facts.PAUSES, {}):
            self.kept[ticket_facts.PAUSES] = pauses
            self.save(ticket_facts.PAUSES)
        who = self.working(facts)
        started = self.starts.who()
        self.starts.refresh_notices(
            self._failed(),
            {key: repos for key, its in facts.items() if not its.unseen and not its.unconfirmed_writer and (repos := ticket_facts.places(self.world, its))},
        )
        self.back(facts, who, started)
        who |= {key: its for key, its in started.items() if key not in who}
        self.place["repos_of"] = ticket_starts.leaves(self.kept)
        self.starts.goes(facts, pauses.keys())
        if not only:
            from harness_core import older_board

            try:
                older_board.bring(self, who)
            except BROKEN as exc:
                self.kept.setdefault(FAULTS, {})["trouble"] = reason(exc)
                self.save(FAULTS)
        begins = {key: want for key, want in self.starts.shows(facts).items() if key.rpartition("-")[0] in projects}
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
                    prior_requests = mine.get("title_requests")
                    self.ticket(key, mine, its, wanted.get(key))
                    mine |= {"soon": want.soon, "all": want.all_, "at": self.now}
                    if want.points and (not mine.get("title_requests") or prior_requests == mine["title_requests"]):
                        mine["titles_checked"] = self.now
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
        tries = mine["tries"] = mine.get("tries", 0) + 1
        since = mine.setdefault("failed", self.now)
        mine["next"] = self.now + min(FIRST_S * 2 ** min(tries - 1, 6), LONGEST_S)
        if self.now < since + LONGEST_S:
            mine["next"] = min(mine["next"], since + LONGEST_S)
        mine["why"] = why

    def _failed(self) -> dict[str, Row]:
        kept = {
            key: mine
            for key, mine in self.kept.items()
            if "failed" in mine and ticket_of.KEY.fullmatch(key) and not mine.get("gone") and not mine.get("why", "").startswith("No issue ")
        }
        kept |= {key: mine for key, mine in self.kept.get(FAULTS, {}).get("bad", {}).items() if "failed" in mine}
        return kept

    def tells(self) -> None:
        late: dict[str, list[str]] = {}
        kept = self._failed()
        self.starts.refresh_notices(kept)
        for key, mine in kept.items():
            if mine["failed"] <= self.now - LONGEST_S:
                late.setdefault(key.rpartition("-")[0] or key, []).append(key)
        local: dict[str, list[str]] = self.place.setdefault("told", {})
        questions: dict[str, desk.Question] = {}
        corrections: dict[str, set[str]] = {}
        fallback = _fallbacks(self.world) if local and late else {}
        for group in late.values():
            group.sort()
        for project in {*late, *local}:
            keys = late.get(project, [])
            same = keys == local.get(project, [])
            if same and project not in fallback:
                continue
            repos = {repo for key in keys for repo in self.kept.get(key, {}).get("repos") or kept[key].get("repos", ())}
            if keys and not repos:
                repos.update(self.starts.notice_repos(project))
            lead = who_hears.belongs(self.world, repos)
            prefix = f"For more than an hour what happens hasn't reached {', '.join(keys[:5])}{f' and {len(keys) - 5} more' * (len(keys) > 5)}: "
            if same:
                if lead != desk.HARNESS and fallback[project].text.startswith(prefix):
                    corrections[project] = repos
                continue
            why = f"{prefix}{kept[keys[0]].get('why', '')}" if keys else ""
            questions[f"{PART}:{project}"] = desk.Question(lead, f"TICKETS {project}", desk.STUCK, why[: desk.LETTERS])
        here = bool(self.world.here) and self.world.here == threads.machine()
        changed = bool(questions) and here
        if changed:
            desk.questions(self.state, self.now, questions)
            local = self.place["told"] = late
        receipt = neighbours_list.digest(local)
        if changed or self.place.get("shared", neighbours_list.digest({})) != receipt:
            self.place["shared"] = ""
        if here and corrections:
            self._save_alerts(fallback, corrections)
        else:
            self.save(_PLACE)
        if self.place.get("shared") == "" and here and desk.request_share(self.state, self.now):
            self.place["shared"] = receipt
            self.save(_PLACE)

    def _save_alerts(self, before: Mapping[str, desk.Ask], projects: Mapping[str, set[str]]) -> None:
        with desk.writing(self.state) as db:
            current = desk.world(self.state, self.world.here)
            worlds = self.world, current
            open_ = _fallbacks(current)
            rows: list[tuple[str, str]] = []
            for project, repos in projects.items():
                one = before[project]
                if open_.get(project) != one or current.now(one.lead) != self.world.now(one.lead):
                    continue
                lead = who_hears.belongs(self.world, repos)
                owner = self.world.now(lead)
                if any(ticket_starts.notice_owners(world, repos) != {owner} or world.now(lead) != owner for world in worlds):
                    continue
                target = one._replace(lead=lead)
                if all((hears := world.hears(target)).whom == owner and hears.how != who_hears.UNKNOWN for world in worlds):
                    rows.append((one.id, neighbours_list.join(lead)))
            if rows:
                db.execute(
                    """UPDATE desk_asks SET lead = change.value ->> 1 FROM json_each(?) AS change
                       WHERE desk_asks.id = change.value ->> 0 AND over = 0 AND lead = ?""",
                    (json.dumps(rows), neighbours_list.join(desk.HARNESS)),
                )
                self.place["shared"] = ""
            self.save(_PLACE)

    def clean(self, mine: Row, text: str) -> str:
        if not text or not self.private(mine, text):
            return text
        out: list[str] = []
        for line in text.split("\n"):
            parts = [_HIDDEN if self.private(mine, part) else part.removesuffix(".") for part in line.split(". ")]
            said = ". ".join(dict.fromkeys(parts))
            out.append(f"{said}." if line.endswith(".") or parts[-1] == _HIDDEN else said)
        said = "\n".join(dict.fromkeys(out))
        return f"{_HIDDEN}." if self.private(mine, said) else said

    def private(self, mine: Row, text: str) -> bool:
        at = next((self.repos[repo] for repo in mine.get("repos", ()) if repo in self.repos), self.config.home)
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
        asked = max((one["at"] for one in self.kept.get(_WORDS, {}).values() if one["key"] == key), default=0.0)
        said = its.said.when if its.said else 0.0
        return 0 < asked < said and mine.get("at", 0) < said

    def ticket(self, key: str, mine: Row, its: Facts, wanted: Want | None) -> None:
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

    def step(self, key: str, mine: Row, its: Facts, there: There, wanted: Want | None) -> None:
        self.settles(mine, there)
        done = {one["id"] for one in there.items if one["state"] == "done"}
        its = its._replace(steps=[(text, ticked or mine.get("points", {}).get(f"step:{text}", {}).get("id") in done) for text, ticked in its.steps])
        ours = {one["id"] for one in mine.get("points", {}).values() if not one.get("theirs")}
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
        sending: Row = mine.pop("sending", {})
        ours: dict[str, list[str]] = {name: [text] if (text := mine.get("fields", {}).get(name)) else [] for name in FIELDS}
        for name, text in sending.get("fields", {}).items():
            ours[name].append(text or "")
        if "fields" not in mine and any(ticket_shows.SIGN in (there.context.get(name) or "") for name in FIELDS):
            versions = {one["version"] for one in there.past() if _by_us(one)}
            for name in FIELDS:
                ours[name] += [
                    ticket_shows.signed_part(one["context"].get(name) or "")
                    for one in there.contexts
                    if one["issue_version"] in versions and one.get("context")
                ]
        there.fields = {name: ticket_shows.apart(there.context.get(name) or "", ours[name]) for name in FIELDS}
        there.sent = {one["id"]: one for one in sending.get("points", ()) if "id" in one}

    def sends(self, key: str, mine: Row, what: Row, args: Sequence[str], there: There, said: Any = None) -> Row:
        mine["sending"] = what
        self.save(key)
        row: Row = colophon_tickets.call([*args, "--if-version", str(there.version)], stdin="" if said is None else json.dumps(said))
        there.version = int(row.get("issue_version") or row["version"])
        mine["writes"] = mine.get("writes", 0) + 1
        self.wrote[key] = f"{self.wrote.get(key, '')} {args[0]} {args[1]}".strip()
        return row

    def context(self, key: str, mine: Row, want: Want, there: There) -> None:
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
            if page.get("refused") and page.get("target") in linked and linked[page["target"]] > page["reported"]:
                pages[name] = {
                    "at": page["at"],
                    "there": False,
                    "off": page.get("off", False),
                }
        mine.pop("sending", None)
        mine["fields"], mine["pages"] = blocks, pages
        self.save(key)

    def outputs(self, key: str, mine: Row, want: Want, there: There) -> tuple[list[Row], dict[str, Row]]:
        known: dict[str, Row] = dict(mine.get("pages", {}))
        stands = {one["id"]: one for one in there.outputs}
        ops: list[Row] = []
        current: dict[str, tuple[float, Row]] = {}
        latest: dict[tuple[str, str], tuple[float, float, str, Row]] = {}
        words_now = {one["id"]: neighbours_list.digest(one["title"]) for one in there.items if one["kind"] == "criterion" and not one.get("origin")}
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
            return current[link][1]["at"] if link in current and current[link][0] >= at else at

        stamp = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d"
        form = re.compile(
            rf"Walk for {key} at ticket version ([1-9][0-9]*), named ({stamp}\.\d{{6}}) UTC\."
            rf"(?: Page published {stamp}(?:\.\d{{6}})? UTC\.)?",
            re.ASCII,
        )

        def declaration(purpose: str) -> tuple[int, str] | None:
            match = form.fullmatch(purpose)
            return (int(match[1]), match[2]) if match else None

        general = {link: str(uuid.uuid5(uuid.NAMESPACE_URL, f"harness ticket\n{key}\n{link}")) for link, _ in want.pages}
        changes = [(i, i, when) for i, (_, when, _, _) in shown.items()]
        changes += [(link, general[link], issued(link, at)) for link, at in want.pages]
        if stands and any(i not in stands and (k not in known or known[k]["at"] != at and not known[k].get("off")) for k, i, at in changes):
            rows, _ = _pages("context", "view", key, "--issue-version", str(there.version), of="artifacts")
            stands = {one["id"]: one for one in rows}
        linked = {(p.get("site_id"), p.get("work_id")) for p in stands.values() if p.get("path") == "index.html" and declaration(p.get("purpose") or "")}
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
                if last.get("refused") and last.get("refused_version") == pin["version_id"]:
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
            if last and (last.get("off") or last["at"] >= when or (last["there"] and id_ not in stands)):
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
                date = f" on {ticket_shows.clock(published)}" if published is not None else ""
                who = f" by {want.name}" if want.name else ""
                purpose = self.clean(mine, f"Published{date}{who}.")
                ops.append({"id": id_, **{name: page[name] for name in ("site_id", "version_id", "path")}, "purpose": purpose})
        return ops, known

    def points(self, key: str, mine: Row, want: Want, there: There, ticks: Sequence[Row]) -> None:
        known: dict[str, Row] = mine.setdefault("points", {})
        items = {one["id"]: one for one in there.items}
        titles = {one["title"]: one["id"] for one in there.items if one["kind"] == "todo" and "title" in one} if not known else {}
        _same(known, want.points)
        fields = ("title", "state", "note")
        pending: Row = mine.pop("point_edits", {})
        sent = there.sent
        if pending.get("writes") != mine.get("writes", 0):
            pending = {}
        else:
            sent = {**pending.get("items", {}), **sent}
        if sent:
            for saved in known.values():
                edit, current = sent.get(saved["id"]), items.get(saved["id"])
                if edit and current and not saved.get("off"):
                    saved.update({name: edit[name] for name in fields if name in edit and name in current and edit[name] == current[name]})
        drafts: dict[str, Row] = {}
        check: dict[str, str] = {}
        retries: set[str] = set()
        changed: dict[str, Row] = {}
        for one in want.points:
            last = known.get(one.key)
            own = str(uuid.uuid5(uuid.NAMESPACE_URL, f"harness ticket\n{key}\n{one.key}"))
            id_ = last["id"] if last else titles.get(self.clean(mine, one.title), own)
            stands = items.get(id_)
            if last and not stands:
                create = there.sent.get(id_, {})
                reserved = not any(name in last for name in fields)
                legacy = id_ == own and all(name in last and last[name] == create.get(name) for name in fields)
                full = create.get("kind") == "todo" and all(name in create for name in fields)
                if last.get("theirs") or not full or not (reserved or legacy):
                    last["off"] = True
            if last and last.get("off"):
                continue
            row = ticket_shows.row(one)
            row |= {"title": self.clean(mine, row["title"]), "note": self.clean(mine, row["note"] or "") or None}
            op: Row = {name: value for name, value in row.items() if not stands or name in stands and _free(name, value, stands, last, sent.get(id_))}
            if last is None:
                last = known[one.key] = {"id": id_, "theirs": stands is not None and id_ != own}
                if stands:
                    last.update({name: stands[name] for name in row if name != "title" and name in stands})
            retry = last.pop("title_retry", None)
            if stands and stands.get("title") != row["title"]:
                if last.get("theirs") or stands.get("kind") != "todo" or (one.key.startswith("found:") and id_ != own):
                    op.pop("title", None)
                elif last.get("title_version") != there.version or "title" not in op:
                    op.pop("title", None)
                    check[id_] = row["title"]
                    attempt: Row = pending.get("items", {}).get(id_, {})
                    if attempt.get("id") == id_ and attempt.get("kind") == "todo" and last.get("title_version") == pending.get("version"):
                        retry = [pending.get("version"), last.get("title"), attempt.get("title")]
                    if id_ == own and stands.get("title") and retry == [there.version - 1, stands["title"], row["title"]]:
                        retries.add(id_)
            if op or id_ in check:
                drafts[id_] = op
                changed[id_] = last
        unresolved: dict[str, str] = {}
        if check:
            authors = _title_authors(there, {id_: items[id_] for id_ in check}, self.place.get("user", ""), retries)
            for id_, title in check.items():
                saved = changed[id_]
                if authors.get(id_):
                    saved["title"] = items[id_]["title"]
                    saved["title_version"] = there.version
                    drafts[id_]["title"] = title
                    continue
                if saved.get("title") == items[id_].get("title"):
                    saved.pop("title", None)
                    saved.pop("title_version", None)
                if id_ not in authors:
                    unresolved[id_] = title
                    if id_ in retries:
                        saved["title_retry"] = [there.version - 1, items[id_]["title"], title]
        ops: list[Row] = [{"id": id_, "kind": "todo", **op} for id_, op in drafts.items() if op]
        wanted = {one.key for one in want.points}
        gone = (
            [name for name, last in known.items() if name.startswith("step:") and name not in wanted and not last.get("off")]
            if any(name.startswith("step:") for name in wanted)
            else []
        )
        if want.stage == LIVE:
            gone += [one.key for one in want.points if not one.done and not known.get(one.key, {}).get("off")]
            ops = [op for op in ops if op["id"] not in {known[name]["id"] for name in gone} or op["id"] in items]
        for name in gone:
            stands = items.get(known[name]["id"])
            if stands and stands["state"] == "open" and not known[name].get("theirs"):
                ops = [op for op in ops if op["id"] != stands["id"]]
                ops.append({"id": stands["id"], "remove": True})
            known[name]["off"] = True
            unresolved.pop(known[name]["id"], None)
        if unresolved:
            mine["title_requests"] = unresolved
        elif want.points:
            mine.pop("title_requests", None)
        ops += ticks
        if ops:
            edits = {op["id"]: op for op in ops if op.get("kind") == "todo"}
            if edits:
                mine["point_edits"] = {"writes": mine.get("writes", 0), "version": there.version, "items": edits}
            sending = [op for op in ops if op["id"] not in items or op["id"] not in edits]
            self.sends(key, mine, {"points": sending}, ["work", "update", key, "--file", "-"], there, ops)
            for id_, edit in edits.items():
                changed[id_].update({name: edit[name] for name in fields if name in edit})
                if "title" in edit:
                    changed[id_]["title_version"] = there.version
            mine.pop("point_edits", None)
        mine.pop("sending", None)
        self.save(key)

    def worker(self, key: str, mine: Row, want: Want, there: There) -> None:
        talk = self.talk(want.worker)
        held = ticket_marks.holder(there.row)
        if not talk or held == talk or want.stage == LIVE:
            return
        if held and held["kind"] == "t3" and held != mine.get("worker"):
            return
        if self.place.get("silent", 0) > self.now - 86_400:
            return
        name = re.sub(r'[^ -~]|["\\\\]', "", self.clean(mine, want.name))[:80] or "An agent"
        os.environ["COLOPHON_AGENT"] = _NAMED.format(f"{AGENT}/{key}", name)
        try:
            self.sends(key, mine, {"worker": talk}, ["issue", "edit", key, "--working-in", json.dumps(talk), "--json"], there)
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
        seen: set[Address] = set()
        while who and who != desk.NOBODY and who not in seen:
            seen.add(who)
            if colophon_tickets.takes_conversation(named := ticket_shows.talk(who)):
                return named
            who = self.world.led.get(who)
        return None

    def moves(self, key: str, mine: Row, want: Want, there: There, step: Row) -> None:
        for one in there.past() if there.row["status"] != ticket_starts.STEP else ():
            if "status" in (one.get("fields") or ()) and one["version"] > 1:
                if not _by_us(one) and colophon_tickets.ticket_time(one["at"]) >= want.at:
                    return
                break
        said: list[str] = []
        if step["to_category"] == "done":
            setup: Row = colophon_tickets.call(["project", "export", key.rpartition("-")[0]])
            said = [f"--comment={self.clean(mine, want.comment)}"]
            if kind := comment_kind(setup, step["id"]):
                said += ["--kind", kind]
        self.sends(key, mine, {"moves": step["to"]}, ["issue", "move", key, step["name"], *said, "--json"], there)
        mine.pop("sending", None)
        self.save(key)


def _fallbacks(world: desk.World) -> dict[str, desk.Ask]:
    if world.trouble or world.lost or world.unread:
        return {}
    found: defaultdict[str, list[desk.Ask]] = defaultdict(list)
    for one in world.asks:
        if not one.over and one.sender[1].startswith(f"{PART}:"):
            found[one.sender[1].partition(":")[2]].append(one)
    return {
        project: one
        for project, items in found.items()
        if len(items) == 1
        and (one := items[0]).sender[0] == world.here
        and one.unit == f"TICKETS {project}"
        and one.kind == desk.STUCK
        and one.lead == desk.HARNESS
        and not one.route
        and not one.original
        and world.open(one)
        and world.mark(one.id).seen < one.at
        and world.hears(one).how != who_hears.UNKNOWN
        and not world.read(one)
    }


class There:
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
            raise TicketCallError("tickets_moved", "Somebody is changing it all the time.")
        self.context: Row = page.get("context") or {}
        self.contexts: list[Row] = page.get("history") or []
        self.outputs: list[Row] = page.get("artifacts") or []
        self.fields: dict[str, tuple[str, str]] = {}
        self.sent: dict[str, Row] = {}
        self._past: list[Row] | None = None

    def past(self) -> list[Row]:
        if self._past is None:
            self._past = colophon_tickets.call(["issue", "history", self.key, "--limit", "200", "--json"])
        return self._past or []


def _due(mine: Row, want: Want, now: float, answers: bool) -> bool:
    if now < mine.get("next", 0):
        return False
    if answers or mine.get("sending") or mine.get("again") or mine.get("failed") or want.soon != mine.get("soon"):
        return True
    unchecked = bool(want.points and mine.get("points")) and mine.get("titles_checked") != mine.get("at")
    return (unchecked or want.all_ != mine.get("all")) and now - mine.get("at", 0) >= CALM_S


def _page_time(value: str | None) -> float | None:
    try:
        return colophon_tickets.ticket_time(value) if value else None
    except TypeError, ValueError, OverflowError, OSError:
        return None


def _page(key: str, link: str) -> Row | None:
    try:
        found: Row = colophon_tickets.call(["context", "targets", key, "--url", link])
    except TicketCallError as exc:
        if unreachable(exc):
            raise
        return None
    page = next(iter(found.get("targets") or ()), None)
    return {**page, "published_at": _page_time(page.get("source_updated_at"))} if page else None


def _by_us(one: Row) -> bool:
    actor: Row = one.get("actor") or {}
    agent: Row = actor.get("agent") or {}
    return str(agent.get("session") or "").startswith(AGENT)


def _title_authors(there: There, items: Mapping[str, Row], user: str, retries: set[str]) -> dict[str, bool]:
    authors: dict[str, bool] = {}
    version = there.version
    if not user:
        return {}
    try:
        for event in there.past():
            if type(event["version"]) is not int or event["version"] != version:
                return {}
            version -= 1
            if not isinstance(event.get("fields"), list) or not isinstance(event.get("changes"), dict):
                return {}
            fields: list[str] = event["fields"]
            detail: Row = event["changes"]
            if not fields or not set(fields) <= detail.keys() or ("work" in detail and "work" not in fields):
                return {}
            changes: list[Row] = detail["work"]["items"] if "work" in fields else []
            if "work" in fields and not changes:
                return {}
            touched: set[str] = set()
            actor: Row = event.get("actor") or {}
            agent: Row = actor.get("agent") or {}
            person: Row = actor.get("person") or {}
            ours = person.get("id") == user and agent.get("provider") == "harness" and agent.get("session") == AGENT
            for change in changes:
                id_ = change["id"]
                if not id_ or id_ in touched or any(change[side]["id"] != id_ for side in ("from", "to") if side in change):
                    return {}
                touched.add(id_)
                if id_ in authors or id_ not in items:
                    continue
                after: Row = change["to"]
                if after["kind"] != "todo" or not after["title"] or after["title"] != items[id_]["title"]:
                    return {}
                if "from" in change:
                    before: Row = change["from"]
                    if before["kind"] != "todo" or not before["title"]:
                        return {}
                    if before["title"] == after["title"]:
                        continue
                if not person.get("id") or event.get("kind") != "updated" or event.get("via") not in ("mcp", "cli", ticket_back.SCREEN):
                    return {}
                authors[id_] = ours and event["via"] != ticket_back.SCREEN
            if event["version"] == there.version:
                authors.update(dict.fromkeys(retries - touched, True))
            if len(authors) == len(items):
                break
    except BROKEN:
        return {}
    return authors


def _same(known: dict[str, Row], points: Iterable[Point]) -> None:
    new = [one.key for one in points if one.key not in known and one.key.startswith("step:")]
    there = {one.key for one in points}
    old = [name for name in known if name.startswith("step:") and name not in there]
    for name in new:
        alike = max(old, key=lambda one: SequenceMatcher(None, one, name).ratio(), default="")
        if alike and SequenceMatcher(None, alike, name).ratio() >= _ALIKE:
            known[name] = known.pop(alike)
            old.remove(alike)


def _free(name: str, value: object, stands: Row, last: Row | None, sent: Row | None) -> bool:
    is_ = stands.get(name) or None
    if is_ == (value or None):
        return False
    wrote = [one.get(name) or None for one in (last, sent) if one and name in one]
    return is_ in wrote if wrote else False


def outcomes(items: Sequence[Row], its: Facts, ours: Collection[str] = ()) -> tuple[list[Row], list[str]]:
    how, at = ticket_shows.stage(its, time.time())
    reading = its.read[-1] if its.read else None
    facts = (
        f"Read{f' by {name}' if (name := ticket_shows.provider(reading.model)) else ''} on {ticket_shows.clock(reading.when)}, and found good."
        if reading and reading.state == "go" and how in (GOOD, LIVE)
        else "",
        f"Live since {ticket_shows.clock(at)}." if how == LIVE else "",
    )
    ticks: list[Row] = []
    open_: list[str] = []
    for one in items:
        if one["state"] in ("done", "met"):
            continue
        said = one["title"].lower()
        plain = (
            one["kind"] == "criterion"
            and str(one.get("origin") or "").startswith("type:")
            and not one.get("human_required")
            and not one.get("proof_required")
            and one["state"] == "open"
        )
        why = next((fact for words, fact in zip(_OUTCOMES, facts, strict=True) if any(word in said for word in words)), "")
        if plain and why:
            ticks.append({"id": one["id"], "state": "met", "note": why})
        elif one["id"] not in ours:
            open_.append(one["title"])
    return ticks, open_


def target(row: Row, stage: str, closes: bool) -> Row | None:
    steps: list[Row] = [one for one in row["transitions"] if not one.get("person_only") and {*one.get("checks", ())} <= {"comment_required"}]
    here = f"{row['status']}".lower()

    def like(words: Collection[str], one: Row) -> bool:
        return any(word in f"{one['to']} {one['to_name']}".lower() for word in words)

    def first(words: Collection[str]) -> Row | None:
        going = [one for one in steps if one["to_category"] == "in_progress"]
        return next((one for one in going if like(words, one)), None)

    name = str(next((one["to_name"] for one in row["transitions"] if one["to"] == here), here)).lower()
    is_ = {kind: any(word in f"{here} {name}" for word in words) for kind, words in ((WAITS, _REVIEW), (GOOD, _LANDED))}
    if stage == ticket_shows.MARKED:
        return None
    if stage == LIVE and closes:
        return next((one for one in steps if one.get("outcome") == "completed"), None)
    if stage in (GOOD, LIVE):
        return None if is_[GOOD] else first(_LANDED)
    if stage in (WAITS, READ):
        return None if is_[WAITS] or is_[GOOD] else first(_REVIEW)
    if row["status_category"] == "todo" or (stage == BACK and is_[WAITS]):
        going = [one for one in steps if one["to_category"] == "in_progress" and not like((*_REVIEW, *_LANDED), one)]
        return next(iter(going), None)
    return None


def comment_kind(setup: Row, step: str) -> str:
    flows: list[Row] = setup["workflows"]
    rules: list[Row] = [rule for flow in flows for one in flow["transitions"] if one["id"] == step for rule in one.get("conditions", ())]
    kinds: list[str] = [rule["comment_required"]["kind"] for rule in rules if "kind" in (rule.get("comment_required") or ())]
    return kinds[0] if kinds else ""


def unreachable(exc: Exception) -> bool:
    if isinstance(exc, TicketCallError):
        return exc.reason.lower().startswith(("could not reach", "your session", "not signed in"))
    return isinstance(exc, HarnessError) and exc.code.startswith("colophon_")


def reason(exc: Exception) -> str:
    if isinstance(exc, TicketCallError):
        return exc.reason or exc.code
    if isinstance(exc, pieces.No):
        return exc.said
    if isinstance(exc, HarnessError):
        return {"colophon_not_installed": "this machine has no ticket program that it may run.", "colophon_timeout": "Colophon hasn't answered in time."}.get(
            exc.code, f"{exc.code}."
        )
    return f"Colophon's answer isn't as expected ({type(exc).__name__})."
