import hashlib
import json
import re
import sqlite3
import time
import tomllib
import uuid
from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Final, NamedTuple, cast

from harness_core import (
    desk,
    files,
    host,
    move_t3,
    neighbours,
    neighbours_list,
    paths,
    t3_runs,
    threads,
    who_hears,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.threads import Address

type Places = dict[str, tuple[Row | None, str]]
type Change = tuple[move_t3.ListOrder, str, Row]
_WORKS: Final = threads.REQUESTED | {threads.RUNNING, threads.WAITS}
_DEFAULT_HOURS: Final = 12
_MAX_HOURS: Final = 365 * 24
_STOPPED_S: Final = 600
_COLOURS: Final = "sky emerald violet orange pink teal amber indigo".split()
_ROLE: Final = re.compile(r"^(LEAD|CAPTAIN|REVIEWER|WRITER)\b", re.I)


class Turn(NamedTuple):
    ended: float = 0
    typed: float = 0
    helper: bool = False
    created: float = 0
    queued: bool = False


type Activity = dict[Address, Turn]


def completed_hours(config: paths.HarnessPaths) -> tuple[int, str]:
    try:
        raw = host.read(config.config / "thread-list.toml")
        if raw is None:
            return _DEFAULT_HOURS, ""
        data = tomllib.loads(raw.decode())
        hours = data.get("completed_hours")
        if len(data) == 1 and type(hours) is int and 1 <= hours <= _MAX_HOURS:
            return hours, ""
    except HarnessError, ValueError, RecursionError, OverflowError:
        pass
    return _DEFAULT_HOURS, f"Invalid thread-list.toml. Using {_DEFAULT_HOURS} hours. Set only completed_hours to a whole number from 1 to {_MAX_HOURS}."


def activity(state: Path) -> Activity:
    with neighbours.opened(state) as db:
        parts = neighbours_list.parts(db, neighbours_list.THREADS) if db else []
    return {
        (part.machine, thread): Turn(
            row["ended"] + part.shift if row.get("ended") else 0,
            row.get("typed", 0),
            row.get("helper", False),
            row.get("created", 0),
            thread in part.said.get("waits", {}).get("of", {}),
        )
        for part in parts
        for thread, row in part.said["threads"].items()
    }


def _letters(text: str, size: int) -> str:
    return re.sub("[^a-z]", "", text.casefold()).ljust(size, "b")[:size]


def _worker(title: str, thread: str) -> str:
    if _ROLE.match(title) and " · " in title:
        title = title.partition(" · ")[2]
    n = int.from_bytes(hashlib.sha256(thread.encode()).digest())
    return "c" + _letters(title, 6) + chr(98 + n % 25) + chr(98 + n // 25 % 25)


def _group(name: str) -> Row:
    colour = _COLOURS[hashlib.sha256(name.encode()).digest()[-1] % len(_COLOURS)]
    id_ = uuid.uuid5(uuid.NAMESPACE_URL, "agent-harness:project:" + name)
    icon = {"kind": "lucide", "name": "users", "color": colour}
    return {"id": str(id_), "name": name, "icon": icon}


def _plain(title: str) -> str:
    name = re.sub("[-_]+", " ", title.removesuffix(", moved threads")).strip()
    return name.title() if name.islower() else name


def _names(world: desk.World) -> dict[Address, str]:
    names: dict[str, set[str]] = defaultdict(set)
    for who, name in world.projects.items():
        if name and ", moved" not in name:
            for repo in world.repos.get(who, ()):
                names[repo].add(name)
    parts = {part for _, part, _ in world.heirs if desk.is_project(part)}
    leads = {who_hears.whose(world, part) for part in parts}
    out: dict[Address, str] = {}
    for lead in leads:
        own = {name for repo in world.repos.get(lead, ()) for name in names[repo]}
        fallback = world.projects.get(lead, "").removesuffix(", moved threads")
        raw = min(own, key=lambda n: (len(n), n), default=fallback)
        name = _plain(raw)
        if name and lead in world.titles:
            out[lead] = name
    return out


def _children(world: desk.World, visible: set[Address], leads: set[Address]) -> dict[Address, list[Address]]:
    children: dict[Address, list[Address]] = defaultdict(list)
    for who in visible - leads:
        parent = who_hears.leads(world, who)
        seen = {who}
        while parent and parent not in visible and parent not in seen:
            seen.add(parent)
            parent = who_hears.leads(world, parent)
        if parent and parent not in seen:
            children[parent].append(who)
    return children


def _others(world: desk.World, visible: set[Address], projects: dict[Address, str], children: dict[Address, list[Address]]) -> dict[str, list[Address]]:
    below = {who for people in children.values() for who in people}
    family = list(projects)
    by_name = {projects[lead]: lead for lead in sorted(projects)}
    by_repo = {repo: lead for lead in sorted(projects) for repo in world.repos.get(lead, ())}
    others: dict[str, list[Address]] = defaultdict(list)
    for who in visible - below - projects.keys():
        name = _plain(world.projects.get(who, ""))
        lead = by_name.get(name) or next((by_repo[r] for r in sorted(world.repos.get(who, ())) if r in by_repo), None)
        if lead:
            children[lead].append(who)
    for who in family:
        family.extend(children[who])
    for who in visible.difference(family):
        if name := _plain(world.projects.get(who, "")):
            others[name].append(who)
        children.pop(who, None)
    return others


def places(world: desk.World, now: float, turns: Activity) -> tuple[Places, float]:
    stays_s = completed_hours(paths.resolve())[0] * 3600
    visible = {who for who in (world.states.keys() & world.titles.keys()) - world.done - world.moving if world.now(who) == who}
    active = {who for who in visible if world.states[who] in _WORKS or (turns.get(who, Turn()).queued and who not in world.queue_held)}
    projects = {lead: name for lead, name in _names(world).items() if lead in visible}
    registered = set(projects)
    children = _children(world, visible, registered)
    local: Places = {}
    alarm = float("inf")

    def expires(who: Address, minimum_s: int = 0) -> float:
        last = turns.get(who, Turn()).ended or world.began.get(who, 0)
        if not last or world.states[who] == "new":
            return 0
        keep = stays_s if world.rests(who) else _STOPPED_S
        return last + max(minimum_s, keep)

    for name, members in _others(world, visible, projects, children).items():
        candidates = [who for who in members if not turns.get(who, Turn()).helper]
        if not candidates:
            continue
        if active.isdisjoint(members):
            due = max(expires(who, 86_400) for who in members)
            if due <= now:
                local.update({who[1]: (None, "") for who in candidates if who[0] == world.here})
                continue
            alarm = min(alarm, due)
        if not any(turns.get(who, Turn()).typed for who in candidates):
            conversations = [who for who in candidates if world.led.get(who, desk.NOBODY) not in world.moves]
            candidates = conversations or candidates
        if all(turns.get(who, Turn()).created for who in candidates):
            head = max(candidates, key=lambda who: (turns[who].typed, -turns[who].created, who))
        else:
            head = max(candidates, key=lambda who: (turns.get(who, Turn()).typed, world.states[who] in _WORKS, world.began.get(who, 0), who))
        projects[head] = name
        children[head] = [who for who in members if who != head]

    for lead, name in projects.items():
        captains: dict[Address, str] = {}
        for who in children[lead]:
            title = world.titles[who][0]
            if lead not in registered or not title.casefold().startswith("captain · "):
                continue
            if world.states[who] in ("failed", "interrupted", "cancelled"):
                due = expires(who, 86_400)
                if due <= now:
                    continue
                alarm = min(alarm, due)
            captains[who] = title.split(" · ", 2)[1]
        group, order = _group(name), {lead: _letters(name, 3)}
        family = [lead]
        for parent in family:
            for who in children[parent]:
                if who in order:
                    continue
                if subject := captains.get(who):
                    step = "b" + _letters(subject, 8)
                else:
                    step = _worker(world.titles[who][0], who[1])
                order[who] = order[parent] + "n" + step
                family.append(who)
        if lead in registered and not active.isdisjoint(family):
            active.add(lead)
        stays = {lead, *captains}
        for who in reversed(family):
            if who in active or not stays.isdisjoint(children[who]):
                stays.add(who)
            if who not in stays and (until := expires(who)) > now:
                stays.add(who)
                alarm = min(alarm, until)
            if who[0] == world.here:
                rank = "d" if who in active else "e"
                local[who[1]] = (group, rank + order[who] + "b") if who in stays else (None, "")
    return local, alarm


_RECEIPTS: Final = "orchestration_command_receipts"
_THREADS: Final = "orchestration_v2_projection_threads"
_COLUMNS: Final[dict[str, dict[str, str]]] = {
    _RECEIPTS: dict.fromkeys(
        ("aggregate_kind", "aggregate_id", "command_type", "command_id", "status"),
        "TEXT",
    ),
    _THREADS: dict.fromkeys(("thread_id", "payload_json", "archived_at", "deleted_at"), "TEXT"),
}
_NEW: Final = f"""
    SELECT aggregate_id, command_type, command_id FROM {_RECEIPTS} NOT INDEXED
    WHERE rowid > ? AND aggregate_kind = 'thread' AND status = 'accepted'
      AND command_type IN ('thread.group.set', 'thread.pin', 'thread.unpin', 'thread.pin.reorder',
                           'thread.create')
    ORDER BY rowid"""
_HERE: Final = f"""
    SELECT t.thread_id, json_extract(t.payload_json, '$.group', '$.pinnedAt', '$.pinOrderKey', '$.snoozedUntil')
    FROM json_each(?) k CROSS JOIN {_THREADS} t ON t.thread_id = k.value
    WHERE t.deleted_at IS NULL AND t.archived_at IS NULL AND json_valid(t.payload_json)
      AND {threads.OPEN_THREAD} AND NOT ({threads.DEPARTED})
      AND json_extract(t.payload_json, '$.settledAt') IS NULL
      AND (json_extract(t.payload_json, '$.lineage.parentThreadId') IS NULL
           OR json_extract(t.payload_json, '$.lineage.relationshipToParent') IS NOT 'subagent')"""


class Receipts(NamedTuple):
    created: set[str]
    grouped: set[str]
    ours: set[str]
    manual_group: set[str]
    manual_pin: set[str]


def _choices(db: sqlite3.Connection, note: Path) -> Receipts:
    saved = cast(Row, files.read_state(note))
    head = f"SELECT rowid, command_id FROM {_RECEIPTS} ORDER BY rowid DESC LIMIT 1"
    row, command_id = db.execute(head).fetchone() or (0, "")
    after = saved.get("row", 0)
    check = f"SELECT command_id FROM {_RECEIPTS} WHERE rowid = ?"
    if after and db.execute(check, (after,)).fetchone() != (saved["id"],):
        saved, after = {}, 0
    seen = Receipts(*(set[str](saved.get(k, ())) for k in Receipts._fields))
    for thread, kind, command in db.execute(_NEW, (after,)):
        if kind == "thread.create":
            if command.startswith("harness:"):
                seen.created.add(thread)
            continue
        agent = command.startswith(("harness:", "mcp:", "spawn-group:"))
        if kind == "thread.group.set":
            seen.grouped.add(thread)
            field = seen.manual_group
        else:
            field = seen.manual_pin
            if command.startswith("harness:") and kind in (
                "thread.pin",
                "thread.pin.reorder",
            ):
                seen.ours.add(thread)
        if agent or kind == "thread.unpin" and thread not in seen.ours:
            field.discard(thread)
        else:
            field.add(thread)
    if after != row:
        new = dict(row=row, id=command_id, **seen._asdict())
        files.atomic_write(note, json.dumps(new, default=list).encode(), durable=False)
    return seen


def _read(state: Path, local: Places) -> tuple[Receipts, list[tuple[str, str]]]:
    note = neighbours.store(state).with_name("thread-list.json")
    with (
        files.exclusive_lock(note.with_suffix(".lock")),
        t3_runs.table_reader(
            _COLUMNS,
            {},
            functions=("json_extract", "json_valid", "coalesce"),
            rowids=(_RECEIPTS,),
        ) as db,
    ):
        choices = _choices(db, note)
        rows = db.execute(_HERE, (json.dumps(list(local)),)).fetchall() if local else []
    return choices, rows


def receipts(state: Path) -> Receipts:
    return _read(state, {})[0]


def changes(state: Path, local: Places, *, groups: bool = True) -> list[Change]:
    if not local:
        return []
    out: list[Change] = []
    seen, rows = _read(state, local)
    for thread, data in rows:
        has, pinned, key, asleep = json.loads(data)
        group, order = local[thread]
        if groups and thread not in seen.manual_group and group != has:
            change = {"group": group, "expectedGroup": has}
            out.append(("thread.group.set", thread, change))
        if thread in seen.manual_pin or asleep:
            continue
        if order and not pinned:
            out.append(("thread.pin", thread, {"orderKey": order}))
        elif order and order != key:
            out.append(("thread.pin.reorder", thread, {"orderKey": order}))
        elif not order and pinned:
            out.append(("thread.unpin", thread, {}))
    return out


def arrange(state: Path, local: Places) -> bool:
    if not local:
        return True
    enabled = move_t3.groups_enabled()
    if enabled is None and any(group for group, _ in local.values()):
        move_t3.enable_groups()
        enabled = move_t3.groups_enabled()
    pending = changes(state, local, groups=bool(enabled))
    if not pending:
        return True
    ok = True
    with move_t3.list_orders({kind for kind, _, _ in pending}) as give:
        wanted = {thread: local[thread] for _, thread, _ in pending}
        fresh = changes(state, wanted, groups=bool(move_t3.groups_enabled()))
        fresh.sort(key=lambda item: item[0] != "thread.pin")
        for kind, thread, fields in fresh:
            if kind not in give:
                ok = False
                continue
            try:
                give[kind](thread, fields)
            except move_t3.Refused:
                ok = False
    return ok


def look(state: Path) -> float:
    if not (here := threads.machine()):
        return float("inf")
    try:
        world = desk.glimpse(state, here)
        if world.trouble or world.machines.get(here):
            raise HarnessError("thread_list_unavailable")
        local, alarm = places(world, time.time(), activity(state))
        if arrange(state, local):
            return alarm
    except (*neighbours.broken(), move_t3.Changed, move_t3.Lost):
        pass
    return time.time() + 60


class Beside:
    def __init__(self, state: Path) -> None:
        self.state = state
        self.pool = ThreadPoolExecutor(1)
        self.now: Future[float] | None = None
        self.next = 0.0

    def goes(self) -> None:
        if time.monotonic() >= self.next and (self.now is None or self.now.done()):
            self.next = time.monotonic() + 10
            self.now = self.pool.submit(look, self.state)

    def ends(self) -> None:
        self.pool.shutdown()
        if self.now and (due := self.now.result()) < float("inf"):
            neighbours.wakes_at(self.state, max(time.time() + 1, due))
