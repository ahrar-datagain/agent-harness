"""Who takes an older fault, when they hear of it, and what a mender needs to start again with an empty memory."""

from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from importlib import import_module
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    desk,
    files,
    migration_view,
    neighbours,
    older,
    readings,
    t3_runs,
    threads,
    who_hears,
    words,
)
from harness_core.desk import World
from harness_core.older import Fault, Group, Mender
from harness_core.threads import Address

_HOUR: Final = 3600
_BEFORE: Final = 20 * 60
_MOST: Final = 3
_HEAVY: Final = readings.WEIGHTS
_HEAD: Final = f"{who_hears.OURS} Older faults:"
_WITH: Final = "This came with a piece that is not out yet"
GIVEN: Final = older.GIVEN


class Given(NamedTuple):
    who: Address | None
    due: float
    why: str


def _due(weight: str, at: float, zone: tzinfo | None) -> float:
    if weight == "CRITICAL":
        return at + 2 * _HOUR
    if weight != "HIGH":
        return 0
    then = datetime.fromtimestamp(at, zone)
    evening = then.replace(hour=18, minute=0, second=0, microsecond=0)
    if then > evening:
        return (evening + timedelta(days=1)).replace(hour=12).timestamp()
    return evening.replace(hour=22).timestamp()


def available(world: World, who: Address) -> bool:
    return who_hears.reach(world, who).how in (who_hears.STEP, who_hears.WAKE)


def give(
    all_: Mapping[str, Fault],
    one: Fault,
    at_it: Sequence[Address],
    wrote: Address | None,
    can: Callable[[Address], bool],
    now: float,
    *,
    with_writer: Address | None = None,
    load: Mapping[Address, int] | None = None,
    zone: tzinfo | None = None,
) -> Given:
    """Choose from one snapshot. The minute look shares its count between decisions."""
    if one.weight not in _HEAVY:
        return Given(None, 0, "For whoever next changes this place")
    if load is None:
        zone = zone or words.zone()
        load = Counter(
            other.who
            for other in all_.values()
            if other.who and other.state == older.OPEN and other.id != one.id
        )
    due = _due(one.weight, one.at or now, zone)
    current = next((who for who in at_it if can(who)), None)
    for who, why in (
        (with_writer, _WITH),
        (current, "Working here now"),
        (wrote, "Wrote these lines in the last seven days"),
    ):
        if who and can(who):
            if load.get(who, 0) >= _MOST:
                return Given(None, due, "The writer already has three open repairs")
            return Given(who, due, why)
    return Given(None, due, "No writer at this place can take it")


def _clock(at: float, zone: tzinfo | None) -> str:
    return datetime.fromtimestamp(at, zone).strftime("%d %b %H:%M %Z")


def _place(one: Fault) -> str:
    name = f" in `{one.place}`" if one.place else ""
    return f"`{one.path}:{one.line}`{name}"


def _line(one: Fault, zone: tzinfo | None) -> str:
    day = (
        "start now for the next release"
        if one.weight == "CRITICAL"
        else (f"by {_clock(one.due, zone)}" if one.due else "check while you are here")
    )
    gone = " The place is gone. Is the fault gone too?" if one.gone else ""
    source = (
        one.source
        or f'`t3_thread_read(threadId="{one.reader[1]}", environmentId="{one.reader[0]}")`'
    )
    similar = f" Looks like {one.similar.rstrip('.')}." if one.similar else ""
    also = f" Also {one.also.rstrip('.')}." if one.also else ""
    repair = f" Earlier work: {one.repair.rstrip('.')}." if one.repair else ""
    return (
        f"{one.id} {one.weight}, {day}: {one.what.rstrip('.')}. Where: {_place(one)}.{also} "
        f"When: {one.day.rstrip('.')}.{gone}{similar}{repair} From {source.rstrip('.')}."
    )


def _instructions(one: Fault) -> str:
    return (
        "First check whether each fault is real. If you are changing that function, mend it in your piece. Otherwise give it a piece of its own. "
        "Put a line of its own in the commit message for each repair, for example "
        f"`Mends: {one.id}`. Ask the reader only whether the repair worked and what it broke.\n"
        f'If it is no fault, use `harness older no {one.id} "because ..."`. '
        f'If it belongs elsewhere, use `harness older back {one.id} "because ..."`. '
        f"See its ticket with `harness older ticket {one.id}`."
    )


def _page(state: Path, who: Address) -> Path:
    return state / "older" / "menders" / (desk.key(*who) + ".md")


def page(state: Path, who: Address) -> Path:
    """Keep a mender's own notes when it registers again."""
    path = _page(state, who)
    if path.is_file():
        return path
    files.ensure_private_dir(path.parent, base=state)
    files.atomic_write(
        path,
        b"# How this part works and what went wrong in earlier repairs\n",
        replace=False,
    )
    return path


def _launch(project: str) -> str:
    from harness_core.catalog import Catalog

    chosen = Catalog().resolve("claudeAgent", "claude-opus", "xhigh")
    if not chosen["ok"] or chosen["applied_effort"] != "xhigh":
        return "The mender's model is unavailable. Check `harness roster resolve claudeAgent/claude-opus --effort xhigh` and choose a model."
    model: str = chosen["target"]["model"]
    version = model.removeprefix("claude-opus-").replace("-", ".")
    call = {
        "title": f"MENDER · older faults of {project}, one group at a time · Claude Opus {version} xhigh (repairs to existing code)",
        "environmentId": "auto",
        "workspaceStrategy": {"type": "worktree"},
        "modelSelection": {
            "instanceId": "claudeAgent",
            "model": model,
            "options": {"effort": "xhigh"},
        },
        "message": "You mend older faults. Run harness older mender now. Once registered, end your turn. The next message brings a group.",
    }
    return (
        "`t3_thread_launch("
        + json.dumps(call, ensure_ascii=False, separators=(",", ":"))
        + ")`"
    )


_SORT: Final = (
    "These belong to no group yet. Read each at its place. When an open group's cause explains a line, "
    "use `harness older group ID --to GROUP`. When two or more have a cause of their own, use "
    '`harness older group ID ID --new "name"`. Mend what stands alone by itself.'
)


def _detail(r: _Round, group: Group | None, one: Fault) -> str:
    text = _line(one, r.zone)
    if one.state == older.MENDED:
        return f"{one.id} awaits publication of {one.commit[:12]}. Do not repair it again. {one.what.rstrip('.')}. {_place(one)}."
    if group and group.rest:
        near = ", ".join(f"{g.id} {g.name}" for g in older.near(r.world, one))
        if near:
            text += f" Same file, only a hint: {near.rstrip('.')}."
    return text


def _rights(group: Group) -> str:
    return (
        "If you are running on Codex, leave sign in, keys and decisions about who may see or do what to another mender. "
        f'For such a group run `harness older back {group.id} "about rights"` at once and stop.'
    )


def _start(
    r: _Round,
    who: Address,
    group: Group,
    faults: Sequence[Fault],
    also: Sequence[Fault],
) -> str:
    """Only a registered mender begins without memory. A named writer knows the place already."""
    mine = [one for one in faults if one.who == who and one.state == older.OPEN]
    ids = " ".join(one.id for one in mine[:2])
    work = older.work(r.world)
    names = {one.repo: work.names.get(one.repo, "this repository") for one in faults}
    folder = work.people.get(who, {}).get("folder", "your current worktree")
    if r.tickets is None:
        r.tickets = import_module("harness_core.older_board").tickets(r.state, r.world)
    ticket = group.ticket or (r.tickets or {}).get(group.id, "")
    start = [
        "Here is the rest of the project to sort."
        if group.rest
        else "Your lead has given you this group. If you are working on it already, go on where you are. "
        "Only the numbers for `Mends:` and how to close each line are new. Keep your current work and context."
    ]
    end = ""
    if who in r.crew:
        lead = r.crew[who].lead
        title = r.world.titles.get(lead, ("your lead", 0))[0]
        if not (group.manual or group.rest):
            start = [
                f"You mend older faults for {title}. You begin with an empty memory on purpose. This message and your page are all you need.",
                "Preserve earlier work. Start a clean branch in your own worktree from the newest published line.",
            ]
        start += [
            f"Read your page `{page(r.state, who)}` first and follow the repository instructions. "
            "Put anything your lead gives you by message outside a group onto that page at once. Remove it when done.",
            _rights(group),
        ]
        end = " Add or sharpen one line on your page about how this subject works and what went wrong. Keep at most 40 lines. Then end your turn."
    step = (
        _SORT
        if group.rest
        else (
            "Before the first change write three lines. (a) The exact place shared by at least two faults still open. "
            "(b) One other cause for the loudest fault and what rules it out. (c) Which paths would bypass your repair. "
            f'Put (a) and only the numbers it explains in `harness older group {group.id} --cause "..." --explains ID ID --name "what goes wrong for a person"`. '
            'Move unrelated lines at once with `harness older group ID --to GROUP` or `--new "name"`. '
            'If no two share a cause, say `--cause "none: ..."` and mend them one by one.'
        )
    )
    if not group.rest and (
        len(faults) >= 3 or len({(f.repo, f.path) for f in faults}) > 1
    ):
        step += (
            ' Before coding, send the three lines with `harness desk say --word "May I repair it here? (a) ... (b) ... (c) ..." '
            '--until-then "I mend the lines that stand alone"`. For a rebuild or a pending decision, wait for your lead’s answer. '
            "Otherwise begin the common repair after the answer or after 30 minutes without one."
        )
    return "\n".join(
        [
            *start,
            f"Group {group.id}. {group.name.rstrip('.')}. Due {_clock(group.due, r.zone)}. Folder `{folder}`. "
            f"Repositories: {', '.join(sorted(names.values()))}."
            + (f" Ticket {ticket}." if ticket else "")
            + (f" Cause recorded: {group.cause.rstrip('.')}." if group.cause else ""),
            "1. Read all lines and original reports. Take a CRITICAL line of yours first, as its own piece. Leave work already with another writer to them.",
            *(
                _detail(r, group, one)
                + f" Repository {names[one.repo]}."
                + (f" Already with {one.who[1]}." if one.who and one.who != who else "")
                for one in faults
            ),
            *("Also here. " + _line(one, r.zone) for one in also),
            '2. Check each place in the newest published version. Close what is gone or was no fault with `harness older no ID "because ..."`.',
            f"3. {step}",
            "4. Repair a shared cause once where those lines meet. Go through every line again. Mend separately only what is left.",
            f"5. Name exactly the faults each commit ends on a line of its own, for example `Mends: {ids}`. "
            "Hand in after at most five faults or about 400 changed lines, whichever comes first. "
            "For a common cause hand in the place itself with two or three callers first. Follow with the other callers in commits on top. "
            "Use the usual checks after each edit. Show it on the running program before `harness desk say --ready` for the next small release. "
            "Ask the reader only whether it works and what it broke. Continue at once without waiting for the reader. "
            "If your commit is visible only here, run `harness older mended ID --commit COMMIT` for each repair."
            + end,
        ]
    )


def assigned(
    all_: Mapping[str, Fault], one: Fault, who: Address, now: float
) -> tuple[dict[str, Any], str]:
    """Only automatic choices stop at three. Tell the lead about the writer's load."""
    load = sum(
        f.who == who and f.state == older.OPEN and f.id != one.id for f in all_.values()
    )
    zone = words.zone()
    changes: dict[str, Any] = dict(
        who=who,
        since=now,
        due=_due(one.weight, now, zone) or group_day(now, zone),
        why="Given by the lead",
        manual=True,
        unheard=0,
        told=0,
        asked=0,
    )
    if one.state == older.LIES:
        changes["state"] = older.OPEN
    return (
        changes,
        f"That writer already has {load} open repairs." if load >= _MOST else "",
    )


def group_day(now: float, zone: tzinfo | None) -> float:
    here = datetime.fromtimestamp(now, zone)
    if here.hour >= 12:
        here += timedelta(days=1)
        hour = 18
    else:
        hour = 22
    return here.replace(hour=hour, minute=0, second=0, microsecond=0).timestamp()


def _priority(one: Fault) -> tuple[bool, float, str]:
    return one.weight != "CRITICAL", one.at, one.id


def _rank(lines: Sequence[Fault]) -> tuple[bool, int, float, str]:
    return (
        all(one.weight != "CRITICAL" for one in lines),
        -sum(one.weight == "HIGH" for one in lines),
        min(one.at for one in lines),
        lines[0].group,
    )


type Changes = dict[str, dict[str, Any]]


@dataclass
class _Round:
    """One view of the desks, and one batch of decisions. Do not tell anybody until that batch is on disk."""

    state: Path
    world: World
    now: float
    zone: tzinfo | None
    faults: dict[str, Fault]
    groups: dict[str, Group]
    crew: dict[Address, Mender]
    limited: dict[Address, float] = field(default_factory=dict[Address, float])
    bad: dict[str, Any] = field(default_factory=dict[str, Any])
    archived: set[Address] = field(default_factory=set[Address])
    busy: set[Address] = field(default_factory=set[Address])
    picks: list[str] = field(default_factory=list[str])
    unstaffed: set[str] = field(default_factory=set[str])
    changes: Changes = field(default_factory=dict[str, dict[str, Any]])
    changed_groups: Changes = field(default_factory=dict[str, dict[str, Any]])
    # The tickets that the program has opened, once for all messages of a round.
    tickets: dict[str, str] | None = None

    def change(self, one: Fault | Group, **fields: Any) -> None:
        if isinstance(one, Group):
            self.groups[one.id] = self.groups[one.id]._replace(**fields)
            self.changed_groups.setdefault(one.id, {}).update(fields)
        else:
            self.faults[one.id] = self.faults[one.id]._replace(**fields)
            self.changes.setdefault(one.id, {}).update(fields)

    def save(self) -> None:
        if self.changes or self.changed_groups:
            older.say_many(
                self.state, self.changes, self.now, groups=self.changed_groups
            )
            self.changes.clear()
            self.changed_groups.clear()

    def lead(self, one: Fault) -> Address | None:
        group = self.groups.get(one.group)
        return older.owner(self.state, self.world, group, one)

    def can(self, who: Address) -> bool:
        return who not in self.crew and self.ready(who)

    def ready(self, who: Address) -> bool:
        return (
            who not in self.limited
            and not older.away(self.world, who[0], self.now)
            and available(self.world, who)
        )

    def keep(self, item: Fault | Group, who: Address, manual: bool) -> bool:
        """One failed look cannot end an assignment. A silent machine is no evidence about its threads."""
        if manual and who in self.archived:
            return False
        if (
            self.world.machines.get(who[0], "unknown")
            or older.away(self.world, who[0], self.now)
        ) and not manual:
            return True
        if self.ready(who):
            if item.unheard:
                self.change(item, unheard=0)
            return True
        failed = self.world.states.get(who) in ("failed", *threads.BY_HAND)
        last = self.world.last.get(who) if failed else None
        since = item.unheard or self.limited.get(who) or last or self.now
        since = max(item.since, since)
        if since != item.unheard:
            self.change(item, unheard=since)
        return manual or self.now - since < _HOUR


def _archived(r: _Round) -> set[Address]:
    """Only the thread's own machine can distinguish an archived thread from a settled one."""
    world = r.world
    names = {
        who[1]
        for item in (*r.groups.values(), *r.faults.values())
        if item.manual
        and item.who
        and not item.over
        and (who := threads.follow(world.moves, item.who))[0] == world.here
        and who not in world.states
    }
    if not names or world.machines.get(world.here):
        return set()
    table = "orchestration_v2_projection_threads"
    columns: dict[str, dict[str, str]] = {
        table: dict.fromkeys(
            ("thread_id", "archived_at", "deleted_at", "payload_json"), "TEXT"
        )
    }
    with t3_runs.table_reader(
        columns, {}, functions=("json_extract", "json_valid")
    ) as db:
        rows = db.execute(
            f"""SELECT t.thread_id FROM json_each(?) k CROSS JOIN {table} t ON t.thread_id = k.value
                WHERE t.archived_at IS NOT NULL OR t.deleted_at IS NOT NULL
                OR CASE WHEN json_valid(t.payload_json) THEN
                    json_extract(t.payload_json, '$.archivedAt') IS NOT NULL
                    OR json_extract(t.payload_json, '$.deletedAt') IS NOT NULL END""",
            (json.dumps(sorted(names)),),
        )
        return {(world.here, name) for (name,) in rows}


def _writers(r: _Round) -> None:
    """One machine decides the writer. A reply or a missed time sends it on, never back to the writer."""
    world, now = r.world, r.now
    load = Counter(
        world.now(f.who) for f in r.faults.values() if f.who and f.state == older.OPEN
    )
    for one in sorted(r.faults.values(), key=_priority):
        if one.state != older.OPEN:
            continue
        group = r.groups.get(one.group)
        belongs = bool(group and group.who and group.who == one.who)
        manual = one.manual or bool(belongs and group and group.manual)
        if one.home != world.here and not (
            manual and one.who and threads.follow(world.moves, one.who) in r.archived
        ):
            continue
        if one.weight not in _HEAVY and not one.group and not manual:
            r.change(one, state=older.LIES, who=None, due=0)
            continue
        if one.who:
            moved = threads.follow(world.moves, one.who)
            mender = moved in r.crew
            who = moved if mender or manual else world.now(one.who)
            if not r.keep(one, who, manual) or (
                not (manual or mender or belongs)
                and r.ready(who)
                and one.due
                and one.due <= now
            ):
                why = (
                    "The writer is no longer available"
                    if not r.ready(who)
                    else "The writer's time has passed"
                )
                r.change(
                    one,
                    who=None,
                    since=now,
                    due=0,
                    why=why,
                    told=0,
                    asked=0,
                    unheard=0,
                )
                if manual:
                    r.change(one, manual=False)
                load[who] -= 1
            elif not one.due:
                due = _due(one.weight, now, r.zone) or (group.due if group else 0)
                r.change(one, who=who, due=due, since=now, told=0, asked=0)
            elif who != one.who:
                # Moving preserves the recipient. A successor must hear the assignment for themselves.
                if moved == who:
                    r.change(one, who=who)
                else:
                    r.change(one, who=who, since=now, told=0, asked=0)
            continue
        if one.since:
            continue
        if one.weight not in _HEAVY:
            r.change(one, since=now, why="Part of the group")
            continue
        current = [who for who, _ in older.at_it(world, one)]
        writer = older.with_writer(r.state, world, one) if one.came else None
        decision = give(
            r.faults,
            one,
            current,
            older.wrote(r.state, world, one, now),
            r.can,
            now,
            with_writer=writer,
            load=load,
            zone=r.zone,
        )
        if decision.who and decision.due <= now:
            decision = Given(None, 0, "The time had passed when this machine came back")
        if decision.who:
            load[decision.who] += 1
        r.change(
            one,
            who=decision.who,
            since=now,
            due=decision.due if decision.who else 0,
            why=decision.why,
        )


def _busy(r: _Round) -> set[Address]:
    """Only a repair without a reader can time out. A returned repair still needs its conversation."""
    waiting = [
        f
        for f in r.faults.values()
        if f.state == older.MENDED
        and f.who
        and threads.follow(r.world.moves, f.who) in r.crew
    ]
    if not waiting:
        return set()
    known = readings.known(
        r.state, r.world, r.now, [one.commit for one in waiting if one.commit]
    )
    busy: set[Address] = set()
    for one in waiting:
        reading = known.of(one.commit)
        if one.who and (
            reading
            and reading.state in (readings.OPEN, readings.FIX)
            or r.now - one.over < _HOUR
            and not (reading and reading.state == readings.GO)
        ):
            busy.add(threads.follow(r.world.moves, one.who))
    return busy


def _groups(r: _Round) -> None:
    """Reserve one group per available worktree. A lead's hand assignment survives until the writer is gone."""
    world, now = r.world, r.now
    r.busy = _busy(r)
    active = set(r.busy)
    work: dict[str, list[Fault]] = defaultdict(list)
    for one in r.faults.values():
        if one.state == older.OPEN and one.group in r.groups:
            work[one.group].append(one)
    waiting: list[list[Fault]] = []
    for key, batch in work.items():
        group = r.groups[key]
        if group.over:
            continue
        if group.who:
            moved = threads.follow(world.moves, group.who)
            who = moved if moved in r.crew or group.manual else world.now(group.who)
            elsewhere = group.home != world.here and not (
                group.manual and who in r.archived
            )
            if elsewhere or r.keep(group, who, group.manual):
                if any(not f.who or f.who == group.who for f in batch):
                    active.add(who)
                if group.home == world.here and group.who != who:
                    r.change(group, who=who, since=group.since if moved == who else now)
                continue
            r.change(group, who=None, since=0, due=0, asked=0, unheard=0)
            if group.manual:
                r.change(group, manual=False)
        if not older.away(world, group.home, now) and any(
            not f.who and f.since for f in batch
        ):
            waiting.append(batch)

    crew = [m for m in r.crew.values() if r.ready(m.who)]
    for batch in sorted(waiting, key=_rank):
        group = r.groups[batch[0].group]
        repos = {one.repo for one in batch}
        passed = {threads.follow(world.moves, old) for old in group.passed}
        options = [
            m.who
            for m in crew
            if m.who not in passed
            and all(older.covers(world, m, repo) for repo in repos)
        ]
        if not options:
            r.unstaffed.add(group.id)
            continue
        free = next((x for x in options if x not in active), None)
        if group.rest and not free:
            # This inbox needs a recipient even while everybody is mending a named group.
            free = options[0]
        if free:
            active.add(free)
            if group.home == world.here:
                r.change(
                    group,
                    who=free,
                    since=now,
                    due=group_day(now, r.zone),
                    asked=0,
                    unheard=0,
                )
        else:
            # A critical fault can interrupt a busy mender. It never displaces that mender's current group.
            for one in batch:
                if one.weight == "CRITICAL" and not one.who and one.home == world.here:
                    r.change(
                        one,
                        who=options[0],
                        since=now,
                        due=now + 2 * _HOUR,
                        told=0,
                        asked=0,
                    )
    for key, batch in work.items():
        group = r.groups[key]
        if group.who and (group.manual or r.ready(group.who)) and not group.over:
            for one in batch:
                if one.home == world.here and not r.faults[one.id].who:
                    due = now + 2 * _HOUR if one.weight == "CRITICAL" else group.due
                    r.change(
                        one,
                        who=group.who,
                        since=now,
                        due=due,
                        told=0,
                        asked=0,
                        unheard=0,
                    )


class _Notice(NamedTuple):
    key: str
    text: str
    fresh: bool = False
    ring: bool = False
    step_only: bool = False


type Mail = dict[Address, list[_Notice]]


def _key(one: Group | Fault, kind: str) -> str:
    when = one.due if kind == "ask" else one.since
    weight = one.weight if isinstance(one, Fault) else ""
    return desk.key(f"older {kind} {one.id} {weight}", str(float(when)))


def _mark(r: _Round, one: Group | Fault, kind: str) -> bool:
    """A step only writes the standard receipt. Transfer it to the list at the next look, also after a restart."""
    read = r.world.mark(_key(one, kind)).seen
    if read and kind == "ask" and not one.asked:
        r.change(one, asked=read)
    if read and kind == "tell" and isinstance(one, Fault) and not one.told:
        r.change(one, told=read)
    return bool(read)


def _selected(r: _Round, work: Mapping[str, list[Fault]]) -> dict[Address, str]:
    """A mender can have several hand assignments. Keep the one already begun even through a lost reply."""
    choosing: dict[Address, list[Group]] = defaultdict(list)
    for key, batch in work.items():
        group = r.groups.get(key)
        if (
            group
            and not group.over
            and group.who in r.crew
            and group.who
            and any(one.who == group.who for one in batch)
        ):
            choosing[group.who].append(group)
    result: dict[Address, str] = {}
    for who, choices in choosing.items():
        # A queued automatic send is never a reason to erase hand assignments.
        hand = [g for g in choices if g.manual]
        if hand and not any(r.world.mark(_key(g, "start")).seen for g in choices):
            choices = hand
        begun = [g for g in choices if r.world.mark(_key(g, "start")).seen]
        if not begun:
            begun = [g for g in choices if r.world.mark(_key(g, "pick")).seen]
        if begun:
            result[who] = min(begun, key=lambda g: (g.since, g.id)).id
        elif who not in r.busy:
            result[who] = min(
                choices, key=lambda g: (not g.manual, _rank(work[g.id]))
            ).id
    return result


def _interrupt(
    r: _Round,
    who: Address,
    group: Group,
    one: Fault,
    selected: str | None,
    at_step: bool,
) -> bool:
    if who not in r.crew:
        return False
    awake = at_step or who_hears.reach(r.world, who).how == who_hears.STEP
    if selected == group.id and (not awake or group.manual or group.rest):
        return False
    return (
        one.weight == "CRITICAL"
        or group.rest
        and (not awake or r.now - one.since >= _HOUR)
    )


def _messages(r: _Round, at_step: Address | None = None) -> Mail:
    """All messages for local threads. A new group starts by itself even if its mender has other news."""
    mail: Mail = defaultdict(list)
    world, now = r.world, r.now
    work: dict[str, list[Fault]] = defaultdict(list)
    mended: dict[str, list[Fault]] = defaultdict(list)
    beside: dict[tuple[str, str], list[Fault]] = defaultdict(list)
    assigned_here: dict[Address, list[Fault]] = defaultdict(list)
    copies = {**world.older, world.here: older.local(r.state)}

    def replaced(item: Group | Fault) -> None:
        """The home can have given this out while cut off from the lead."""
        kind, receipt, label = (
            ("groups", "start", "Group")
            if isinstance(item, Group)
            else ("faults", "tell", "Fault")
        )
        prior = copies.get(item.home, {}).get(kind, {}).get(item.id, {})
        old = prior.get("who", (0, None))[1]
        if not old or "since" not in prior or not item.who:
            return
        who = threads.follow(world.moves, (old[0], old[1]))
        if who[0] != world.here or who_hears.same(world, who, item.who):
            return
        before = item._replace(since=prior["since"][1])
        notice = _key(before, "reassigned")
        if world.mark(_key(before, receipt)).seen and not world.mark(notice).seen:
            text = f"{label} {item.id} has been given to {item.who[1]}. Stop work on it and tell your lead what you have already changed."
            mail[who].append(_Notice(notice, text, step_only=True))

    for one in r.faults.values():
        if one.state == older.MENDED:
            mended[one.group].append(one)
        elif one.state == older.LIES:
            beside[one.repo, one.path].append(one)
            for who, _ in older.at_it(world, one):
                if who[0] == world.here and (
                    at_step == who
                    or not at_step
                    and who_hears.reach(world, who).how == who_hears.STEP
                ):
                    key = desk.key("older here " + one.id, who[1])
                    if not world.mark(key).seen:
                        mail[who].append(_Notice(key, _line(one, r.zone)))
        elif one.state == older.OPEN:
            work[one.group].append(one)
            if one.manual:
                replaced(one)
            if one.who:
                who = threads.follow(world.moves, one.who)
                group = r.groups.get(one.group)
                if (
                    who not in r.crew
                    and not one.manual
                    and not (group and group.manual and one.who == group.who)
                ):
                    who = world.now(who)
                if who[0] == world.here and (not at_step or at_step == who):
                    assigned_here[who].append(one)

    selected = _selected(r, work)
    for who, lines in assigned_here.items():
        instructions = ""
        lines.sort(key=_priority)
        for one in lines:
            group = r.groups.get(one.group)
            mends = group and group.who == who
            hand = one.manual or bool(group and mends and group.manual)
            if not at_step and not hand and not r.ready(who):
                continue
            if group and mends:
                sent = world.mark(_key(group, "start")).seen
                if not one.told and one.since <= sent and one.due:
                    r.change(one, told=sent)
                    one = r.faults[one.id]
                # The inbox can receive new lines even after its first delivery.
                other = group.rest and who in r.crew and selected.get(who) != group.id
                if (not sent or other and not one.told) and not _interrupt(
                    r, who, group, one, selected.get(who), at_step is not None
                ):
                    continue
            if not one.told and not _mark(r, one, "tell"):
                instructions = instructions or (
                    _SORT if group and group.rest else _instructions(one)
                )
                urgency = (
                    (_rights(group) + " " if group else "")
                    + "Do this first as a separate repair. Then resume your group. "
                    if who in r.crew and one.weight == "CRITICAL"
                    else ""
                )
                with_ = (
                    f" Hold {one.came} for this repair."
                    if one.came
                    and (
                        one.why == _WITH
                        or older.with_writer(r.state, world, one) == who
                    )
                    else ""
                )
                mail[who].append(
                    _Notice(
                        _key(one, "tell"),
                        f"{urgency}A reader of {one.unit} found this where you work. {_detail(r, group, one)}{with_}",
                    )
                )
            elif one.gone:
                key = _key(one, "gone")
                if not world.mark(key).seen:
                    mail[who].append(
                        _Notice(
                            key,
                            f"{one.id}. {_place(one)} is gone. Is the fault gone too?",
                        )
                    )
            if (
                one.due
                and not one.asked
                and (not mends or group and group.due != one.due)
                and now >= one.due - _BEFORE
                and not _mark(r, one, "ask")
            ):
                mail[who].append(
                    _Notice(
                        _key(one, "ask"),
                        f"{one.id} is due {_clock(one.due, r.zone)}. Does that hold? If it has changed, give the new time and a reason with `harness older give {one.id} --until TIME REASON`.",
                    )
                )
        if instructions:
            last = mail[who][-1]
            mail[who][-1] = last._replace(text=last.text + "\n" + instructions)

    for group in sorted(r.groups.values(), key=lambda g: (g.since, g.id)):
        if group.manual and not group.over:
            replaced(group)
        who = group.who
        if not who or who[0] != world.here or group.over:
            continue
        if (at_step and at_step != who) or (
            not at_step and not group.manual and not r.ready(who)
        ):
            continue
        batch = sorted(work[group.id], key=_priority)
        if not any(one.who == who for one in batch):
            continue
        if (
            group.due
            and not group.asked
            and now >= group.due - _BEFORE
            and not _mark(r, group, "ask")
        ):
            mail[who].append(
                _Notice(
                    _key(group, "ask"),
                    f"Group {group.id} is due {_clock(group.due, r.zone)}. Does that hold? If it has changed, say why with `harness older give {group.id} --until TIME REASON`.",
                )
            )
        if who in r.crew and selected.get(who) != group.id:
            continue
        key = _key(group, "start")
        sent = world.mark(key).seen
        if not sent:
            fresh = who in r.crew and not (group.manual or group.rest)
            if fresh and (
                at_step
                or who in r.busy
                or who_hears.reach(world, who).how != who_hears.WAKE
            ):
                continue
            if (
                not at_step
                and who in r.crew
                and not world.mark(pick := _key(group, "pick")).seen
            ):
                r.picks.append(pick)
            # A step takes a new snapshot. Leave just its key until the named
            # writer is actually there to read the brief.
            if group.manual and not at_step and not r.ready(who):
                mail[who].append(_Notice(key, "", step_only=True))
                continue
            paths = {(one.repo, one.path) for one in batch}
            also = [one for path in sorted(paths) for one in beside[path]]
            mail[who].append(
                _Notice(
                    key,
                    _start(r, who, group, batch + mended[group.id], also),
                    fresh=fresh,
                )
            )
            continue
        if (
            who in r.crew
            and world.last.get(who, 0) > sent
            and who_hears.reach(world, who).how == who_hears.WAKE
        ):
            remaining = sum(one.who == who for one in batch)
            key = _key(group, f"rest {remaining}")
            if not world.mark(key).seen:
                mail[who].append(
                    _Notice(
                        key,
                        f"Group {group.id} is still open. Please finish it or tell your lead what is missing. See `harness older`.",
                    )
                )
    return mail


def _step(state: Path, thread: str) -> Path:
    return state / "older" / "steps" / desk.key("older", thread)


def _steps(state: Path, mail: Mail) -> None:
    """Absent on the usual step. Replace each thread's messages together and leave an unchanged file alone."""
    folder = _step(state, "").parent
    files.ensure_private_dir(folder, base=state)
    old = set(folder.iterdir())
    # harness: allow-loop-io one file per recipient with news, regardless of the number of faults
    for who, notices in mail.items():
        if not notices:
            continue
        at = _step(state, who[1])
        old.discard(at)
        data = json.dumps(
            [n.key for n in notices if not n.ring and not n.fresh]
        ).encode()
        if data == b"[]":
            old.add(at)
        elif files.read_bytes(at) != data:
            files.atomic_write(at, data, durable=False)
    # harness: allow-loop-io one trigger file per thread that has read all its news
    for at in old:
        if len(at.name) == 16 and not at.name.startswith("."):
            # harness: allow-private-unlink These are the derived files written just above.
            at.unlink(missing_ok=True)


def _whole(state: Path, key: str, text: str) -> str:
    """A group has no size limit, while a step and a message do. Keep the complete order locally."""
    path = state / "older" / "orders" / f"{key}.md"
    files.ensure_private_dir(path.parent, base=state)
    files.atomic_write(path, text.encode())
    return f"Read your whole order now in `{path}`. It was too long for this message."


def between(state: Path, thread: str, now: float, begins: bool, room: int) -> str:
    """Claim a complete message and its receipt together. A full step leaves the rest for the next one."""
    at = _step(state, thread)
    if not (data := files.read_bytes(at)):
        return ""
    world = desk.glimpse(state, threads.machine())
    mine = world.here, thread
    if threads.follow(world.moves, mine) != mine:
        return ""
    wanted = {key for key in json.loads(data) if not world.mark(key).seen}
    if not wanted or room <= len(_HEAD):
        return ""
    # A command can have closed or reassigned the work since the signal was written.
    current = _snapshot(state, world, now)
    if mine in current.crew:
        current.busy = _busy(current)
    notes = _messages(current, mine).get(mine, ())
    lines = {n.key: n.text for n in notes if n.key in wanted and not n.fresh}
    if not lines:
        return ""
    text = "\n".join(lines.values())
    whole = ""
    if len(_HEAD) + len(text) + 1 > room:
        whole = _whole(state, desk.key(thread, " ".join(lines)), text)
        if len(_HEAD) + len(whole) + 1 > room:
            return ""
    if not (keys := who_hears.claim(state, thread, "older", lines, now, at_step=True)):
        return ""
    with suppress(migration_view.Late):
        desk.spread(state, now)
    return _HEAD + "\n" + (whole or "\n".join(lines[k] for k in keys))


def _recover(r: _Round) -> None:
    """A process may have ended after T3 accepted a message but before the receipt. Search from that attempt.
    The usual desk check of the last 200 messages is not enough before clearing a mender's memory."""
    from harness_core import kept_messages

    with migration_view.opened(desk.store(r.state), desk.HOOK_S) as db:
        if not db:
            return
        tried = db.execute(
            "SELECT thread, at FROM desk_told WHERE what = 'tried:older'"
        ).fetchall()
    # harness: allow-loop-io only a recipient with an interrupted send, one indexed read for all its lines
    for thread, at in tried:
        if not at < r.now or (r.world.here, thread) not in r.world.states:
            continue
        messages = kept_messages.direct(r.world.here, thread, at - desk.NEAR_S)
        keys = {
            key
            for _, text, _ in messages
            # A release from before had more words behind it.
            if text.startswith(_HEAD.rstrip(":"))
            for key in re.findall(r"(?m)^\[older ([0-9a-f]{16})\] ", text)
        }
        if keys:
            with desk.writing(r.state) as db:
                desk.told(
                    db, thread, ["older:" + k for k in keys], r.now, "tried:older", keys
                )
            r.world.marks.update(dict.fromkeys(keys, desk.Mark(r.now, 0, "", r.now)))


def _still_fresh(state: Path, world: World, who: Address, key: str, now: float) -> bool:
    """A hand assignment or a reply may have landed since this look began. Never clear its conversation."""
    current = _snapshot(state, world, now)
    mine = {
        f.group
        for f in current.faults.values()
        if f.who == who and f.state == older.OPEN
    }
    if who not in current.crew or who in current.limited or who in _busy(current):
        return False
    if any(g.manual for g in current.groups.values() if g.id in mine):
        return False
    return any(
        g.id in mine
        and g.who == who
        and not g.over
        and not g.rest
        and key == _key(g, "start")
        for g in current.groups.values()
    )


def _wake(r: _Round, mail: Mail) -> None:
    """Only the recipient's machine sends. Claim together with the step and check T3 again right before sending."""
    from harness_core.kept_messages import LARGEST

    state, world, now = r.state, r.world, r.now
    started = time.monotonic()
    # harness: allow-loop-io one send per resting recipient, all lines together, with a time budget for this look
    for who, notices in mail.items():
        if time.monotonic() - started > 12:
            break
        notices = [n for n in notices if not n.step_only]
        if (
            not notices
            or who in r.limited
            or who_hears.reach(world, who).how != who_hears.WAKE
        ):
            continue
        fresh = next((note for note in notices if note.fresh), None)
        items = [fresh] if fresh else notices
        lines = {n.key: f"[older {n.key}] {n.text}" for n in items}
        if not (keys := who_hears.claim(state, who[1], "older", lines, now)):
            continue
        if fresh and not _still_fresh(state, world, who, fresh.key, now):
            who_hears.claimed(state, who[1], "older", [], now)
            continue
        pending = {key: lines[key] for key in keys}
        text = "\n".join(pending.values())
        if len(text.encode("utf-16-le")) // 2 > LARGEST:
            key = keys[0]
            pending = {key: f"[older {key}] " + _whole(state, key, text)}
        if who_hears.wake(
            state, world, who, pending, now, _HEAD, fresh_context=bool(fresh)
        ):
            with desk.writing(state) as db:
                desk.told(
                    db, who[1], ["older:" + k for k in keys], now, "tried:older", keys
                )
            desk.spread(state, now)


_REPORT: Final = desk.NOTICED + "older:"


def _ring(
    world: World, mail: Mail, lead: Address, unit: str, text: str, at: float
) -> None:
    sender = _REPORT + desk.key(*lead)
    short = desk.short(world.here, sender, unit, at)
    key = desk.key(sender, short)
    if not world.mark(key).seen and world.mark(desk.key(sender, unit)).seen < at:
        mail[lead].append(_Notice(key, f"{unit}. {text} ({short})", ring=True))


def _reports(r: _Round, mail: Mail) -> None:
    """On the lead's machine, one line per decision, however many readers spoke."""
    world, now = r.world, r.now
    lines: dict[Address, dict[str, tuple[str, float]]] = defaultdict(dict)
    waiting: dict[str, list[Fault]] = defaultdict(list)
    leads: dict[str, Address] = {}
    open_: dict[Address, list[Fault]] = defaultdict(list)
    criticals: dict[Address, list[Fault]] = defaultdict(list)
    returned: dict[Address, list[Fault]] = defaultdict(list)
    judged: dict[tuple[Address, str], Counter[str]] = defaultdict(Counter)
    away = {m for m in world.listed if older.away(world, m, now)}
    silent: dict[tuple[Address, str], set[tuple[bool, str]]] = defaultdict(set)
    crew = Counter(m.lead for m in r.crew.values() if r.ready(m.who))
    old = {
        (line.lead, line.unit): line.at
        for line in world.lines
        if line.sender[1].startswith(_REPORT)
    }
    for one in r.faults.values():
        lead = r.lead(one)
        if not lead:
            continue
        leads[one.id] = lead
        group = r.groups.get(one.group)
        # A machine we cannot reach can still be giving its own work out.
        # Count a group once, and a line held separately under its own ID.
        silent_on: set[str] = set()
        if away and one.state in (older.OPEN, older.MENDED):
            item = (
                group
                if group and not group.over and (not one.who or one.who == group.who)
                else one
            )
            who = one.who or item.who
            # Whoever was named by hand has it, however long its home is silent.
            machines = set[str]() if who and item.manual else {one.home, item.home}
            if who:
                machines.add(threads.follow(world.moves, who)[0])
            silent_on = machines & away
            if lead[0] == world.here:
                for machine in silent_on:
                    silent[lead, machine].add((item is group, item.id))
        # The lead already read what was in the group when they assigned it.
        given = group and group.manual and one.why == GIVEN
        urgent = one.weight == "CRITICAL" and not given
        if (
            one.state == older.OPEN
            and one.since
            and not given
            and not silent_on
            and (not one.who or urgent and not one.told and one.who in r.crew)
        ):
            # Before the project name arrives, different readings still share a project.
            project = world.projects.get(lead) or min(
                world.repos.get(lead) or (one.repo,)
            )
            waiting[project].append(one)
        if lead[0] != world.here:
            continue
        if one.state == older.OPEN:
            open_[lead].append(one)
            if urgent:
                criticals[lead].append(one)
        if one.state in (older.NOT, older.CLOSED, older.MENDED) and one.model:
            judged[lead, one.model][one.state] += 1
        if one.repeat and one.state in (older.NOT, older.OPEN):
            returned[lead].append(one)

    for (lead, machine), items in silent.items():
        name = world.told.get(machine, ("", 0))[0] or machine
        last = world.listed[machine]
        groups_ = sum(grouped for grouped, _ in items)
        text = f"Last heard {_clock(last, r.zone)}. Open groups: {groups_}. Single faults: {len(items) - groups_}. Wait or give the work by hand with `harness older give ID --to THREAD`."
        lines[lead][f"Older repairs on {name}"] = text, last + older.AWAY_S
    for lead, critical in criticals.items():
        one = min(critical, key=_priority)
        text = f"{len(critical)} critical. First {one.id}. {_place(one)}. {one.what.rstrip('.')}. See `harness older`."
        unit = "Critical older faults"
        lines[lead][unit] = (
            threads.one_line(text, desk.LETTERS),
            max(older.arrived(world, f) for f in critical),
        )
        _ring(world, mail, lead, unit, *lines[lead][unit])
    for lead, batch in returned.items():
        one = max(batch, key=lambda f: f.seen[-1][0] if f.seen else f.at)
        at = one.seen[-1][0] if one.seen else one.at
        why = (
            f" Dismissed because {one.why.rstrip('.')}."
            if one.state == older.NOT
            else ""
        )
        text = f"{len(batch)} named again. {one.id}. {one.what.rstrip('.')}.{why} New report: {one.repeat.rstrip('.')}."
        lines[lead]["Older faults named again"] = (
            threads.one_line(text, desk.LETTERS),
            at,
        )
    for (lead, model), counts in judged.items():
        number, no = counts.total(), counts[older.NOT]
        if number >= 20 and no * 100 > number * 15:
            text = f"Of {number} judged from {model}, {no} were no fault. Please check whether this reader should continue."
            unit = f"Older faults from {model}"
            lines[lead][unit] = text, old.get((lead, unit), now)

    late: dict[Address, list[Group]] = defaultdict(list)
    back: dict[Address, list[Group]] = defaultdict(list)
    group_leads = {r.faults[id_].group: lead for id_, lead in leads.items()}
    open_groups = {one.group for batch in open_.values() for one in batch}
    for group in r.groups.values():
        if group.over:
            continue
        lead = group_leads.get(group.id)
        if not lead or lead[0] != world.here:
            continue
        if group.id in open_groups and group.due and now >= group.due:
            late[lead].append(group)
        if group.reopened:
            back[lead].append(group)
    for lead, groups in late.items():
        names = ", ".join(g.id for g in groups[:5])
        lines[lead]["Older repairs past their day"] = (
            f"{len(groups)} past their day, including {names}. See `harness older`.",
            max(g.due for g in groups),
        )
    for lead, groups in back.items():
        one = max(groups, key=lambda g: g.reopened)
        lines[lead]["Groups that came back"] = (
            f"{len(groups)} open again. Latest {one.id}. See `harness older`.",
            one.reopened,
        )

    for batch in waiting.values():
        first_fault = min(batch, key=_priority)
        lead = leads[first_fault.id]
        if lead[0] != world.here:
            continue
        count = crew[lead]
        severe = [one for one in batch if one.weight == "CRITICAL"]
        if (
            count
            and not any(one.group in r.unstaffed for one in batch)
            and sum(not one.who for one in batch) <= 24
            and not any(now - one.since > _HOUR for one in severe)
        ):
            continue
        project = (
            world.projects.get(lead)
            or older.work(world).names.get(first_fault.repo)
            or "this project"
        )
        unit = f"Start {'another' if count else 'a'} mender for {project}"
        first = old.get((lead, unit), min(f.since for f in batch))
        text = f"{len(batch)} waiting. {_launch(project)}"
        lines[lead][unit] = text, first
        if severe or now >= first + _HOUR / 2:
            _ring(world, mail, lead, unit, text, first)
    days = older.daily(r.state, world, now, leads=leads)
    bad = Counter[Address]()
    if r.bad:
        end = older.evening(now).timestamp()
        by_reader = {r.faults[key].reader: lead for key, lead in leads.items()}
        # One report can have several lines that the intake could not place.
        counted: set[tuple[Address, float, str]] = set()
        for key, row in r.bad.items():
            if "at" not in row or len(row.get("reader", ())) != 2:
                world.blind.append(f"An older report ({key}) lacks its reader or time.")
                continue
            if row["at"] > end:
                continue
            reader = row["reader"][0], row["reader"][1]
            report = reader, row["at"], row.get("source", "")
            if report in counted:
                continue
            counted.add(report)
            lead = (
                by_reader.get(reader)
                or who_hears.leads(world, reader)
                or world.now(reader)
            )
            bad[lead] += 1
            days.setdefault(lead, older.Daily(end, 0, 0, 0, 0, 0, False))
    missing: dict[Address, Counter[Address]] = defaultdict(Counter)
    for key in open_groups:
        group = r.groups.get(key)
        recipient = group_leads.get(key)
        if (
            group
            and group.manual
            and group.unheard
            and group.who
            and recipient
            and recipient in days
        ):
            if group.unheard + 86400 <= days[recipient].at:
                missing[recipient][group.who] += 1
    for lead, day in days.items():
        # Keep the evening snapshot even if the last repair closes before the
        # next look. An empty day after the final closure has nothing to say.
        if lead[0] == world.here and (day.open or day.mended or day.none or bad[lead]):
            count = crew[lead]
            more = (
                " More open for the second day running. Start one more mender."
                if day.growing and open_.get(lead)
                else ""
            )
            text = f"Yesterday {day.yesterday} open. New {day.new}. Mended {day.mended}. No fault {day.none}. Now {day.open} open. {count} menders working.{more}"
            if bad[lead]:
                text += f" Not understood: {bad[lead]}. See `harness older`."
            if absent := missing.get(lead):
                names = ", ".join(
                    f"{world.titles.get(who, (who[1], 0))[0]} ({number})"
                    for who, number in sorted(absent.items())
                )
                text += f" Unreachable for a day. Groups held: {absent.total()}. {names}. See `harness older`."
            lines[lead]["Older faults at 21:00"] = text, day.at
    _write_reports(r, lines)


def _write_reports(
    r: _Round, lines: Mapping[Address, dict[str, tuple[str, float]]]
) -> None:
    previous: dict[str, dict[str, tuple[str, float]]] = defaultdict(dict)
    for line in r.world.lines:
        if line.sender[0] == r.world.here and line.sender[1].startswith(_REPORT):
            previous[line.sender[1]][line.unit] = line.text, line.at
    new = {
        _REPORT + desk.key(*lead): (lead, reports) for lead, reports in lines.items()
    }
    changes = {
        name
        for name in previous.keys() | new.keys()
        if previous.get(name) != (new[name][1] if name in new else {})
    }
    if changes:
        with desk.writing(r.state) as db:
            # harness: allow-loop-io one call per changed lead, all its reports together
            for name in changes:
                if name in new:
                    desk.reports(db, name, *new[name])
                else:
                    desk.reports(db, name, None, {})
        desk.spread(r.state, r.now)


def _snapshot(state: Path, world: World, now: float) -> _Round:
    facts = older.known(state, world, now)
    groups = older.groups(state, world, now) if facts else {}
    crew = {m.who: m for m in older.menders(state, world)}
    limited = {
        threads.follow(world.moves, ask.sender): ask.at
        for ask in world.asks
        if ask.kind == desk.LIMIT
        and world.states.get(ask.sender) in ("failed", "completed")
        and ask.meanwhile != desk.AGAIN
    }
    bad = older.misunderstood(world)
    return _Round(
        state,
        world,
        now,
        words.zone() if facts or bad else None,
        facts,
        groups,
        crew,
        limited,
        bad,
    )


def _alarm(r: _Round, mail: Mail) -> None:
    """A deadline must bring the next look even if the last agent has gone to sleep."""
    from harness_core import stopped

    now = r.now
    live = [f for f in r.faults.values() if f.state in (older.OPEN, older.MENDED)]
    last = older.evening(now)
    if (
        not live
        and not r.bad
        and max((f.over for f in r.faults.values()), default=0) <= last.timestamp()
    ):
        return
    waits = [(last + timedelta(days=1)).timestamp()]
    machines: set[str] = set()
    for item in (*live, *r.groups.values()):
        if isinstance(item, Group) and item.over:
            continue
        machines.add(item.home)
        if item.who:
            machines.add(threads.follow(r.world.moves, item.who)[0])
        if item.unheard and not item.manual:
            waits.append(item.unheard + _HOUR)
    machines.discard(r.world.here)
    waits.extend(
        r.world.listed[m] + older.AWAY_S for m in machines & r.world.listed.keys()
    )
    if any(
        any(not n.step_only for n in messages)
        for who, messages in mail.items()
        if r.ready(who)
    ):
        waits.append(now + 60)
    for one in live:
        if one.state == older.MENDED:
            waits.append(one.over + _HOUR)
        elif not one.since:
            waits.append(older.reader_until(r.world, one))
        elif not one.who:
            waits.extend((one.since + _HOUR / 2, one.since + _HOUR + 1))
        elif one.due:
            waits.extend((one.due - _BEFORE, one.due))
            if not one.told and one.who in r.crew:
                waits.append(one.since + _HOUR + 1)
    for group in r.groups.values():
        if group.due and not group.over:
            waits.extend((group.due - _BEFORE, group.due))
    # The minute look skips calls less than a minute apart. Do not lose a deadline between two looks.
    at = max(now + 60, min(t for t in waits if t > now))
    with suppress(FileNotFoundError):
        if now + 60 <= stopped.alarm(r.state).stat().st_mtime <= at:
            return
    stopped.look_again(r.state, "older", at, wait=desk.HOOK_S)


def look(state: Path, world: World, now: float) -> None:
    """Right after intake. The caller reports a busy or broken list and retries on the next look."""
    r = _snapshot(state, world, now)
    older.remember_ends(state, world, now)
    if not r.faults:
        if r.bad:
            _reports(r, {})
            _alarm(r, {})
        else:
            _write_reports(r, {})
        return
    _recover(r)
    try:
        r.archived = _archived(r)
    except neighbours.broken() as exc:
        world.blind.append(
            f"Could not check archived threads for older repairs ({type(exc).__name__})."
        )
    _writers(r)
    _groups(r)
    mail = _messages(r)
    r.save()
    if r.picks:
        # If the process ends after sending but before the receipt, retry the same group first.
        desk.note(state, r.picks, now)
    _reports(r, mail)
    _steps(state, mail)
    _alarm(r, mail)
    _wake(r, mail)
