from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from secrets import token_hex
from typing import Final, NamedTuple

from harness_core import desk, landing, migration_view, neighbours_list, own_changes, readings, review_evidence, review_repairs, t3_runs, who_read
from harness_core.neighbours import Row
from harness_core.readings import Hand, Known, Piece
from harness_core.review_repairs import Key

RETURN: Final = "verified_return"
RETIRING: Final = "waiting for confirmation that the earlier review order was never delivered"
RETIRED: Final = "the earlier reservation was retired after the receiving machine confirmed no delivery"
_FIELDS: Final = {"said", "merged", "piece", "provider", "models", "project", "ticket"}


def binding(machine: str, lead: Sequence[str], repo: str, tip: str, reservation: str, target: Row, new: Row) -> str:
    return neighbours_list.digest([machine, lead, repo, tip, reservation, target, new])


def offer(state: Path, machine: str, order: str, scope: str) -> Row:
    if not machine or not order.startswith(readings.OURS) or not scope:
        return {}
    name = "placement:" + order
    with readings.writing(state) as db:
        saved = migration_view.kept(db, name).get(name, {})
        if not saved or saved.get("declined") and saved["scope"] != scope:
            saved = {"scope": scope, "permit": token_hex(16)}
            neighbours_list.keep(db, time.time(), **{name: saved})
        if saved["scope"] != scope:
            return {}
        return {"machine": machine, "scope": scope, "permit": saved["permit"]}


def guarded(state: Path, order: str) -> bool:
    with migration_view.opened(readings.store(state)) as db:
        return bool(db and migration_view.kept(db, "placement:" + order))


def absent(order: str) -> bool:
    commands = "orchestration_command_receipts"
    threads = "orchestration_v2_projection_threads"
    runs = "orchestration_v2_projection_runs"
    messages = "orchestration_v2_projection_messages"
    columns = {commands: {"command_id": "TEXT"}, threads: {"thread_id": "TEXT"}, runs: {"thread_id": "TEXT"}, messages: {"message_id": "TEXT"}}
    index = runs + "_thread_ordinal_idx"
    ask = f"""SELECT 1 FROM {commands} WHERE command_id=?1
              UNION ALL SELECT 1 FROM {threads} WHERE thread_id=?1
              UNION ALL SELECT 1 FROM {runs} INDEXED BY {index} WHERE thread_id=?1
              UNION ALL SELECT 1 FROM {messages} WHERE message_id=?2 LIMIT 1"""
    with t3_runs.table_reader(columns, {index: ("thread_id", "ordinal")}, functions=()) as db:
        return db.execute(ask, (order, order + ":first")).fetchone() is None


def decide(state: Path, order: str, tip: str, permit: Row, refusal: str, now: float, retry: float) -> str:
    name = "placement:" + order
    with readings.writing(state) as db:
        saved = migration_view.kept(db, name).get(name)
        if not saved or saved["scope"] != permit["scope"] or saved["permit"] != permit["permit"]:
            return "wait"
        if saved.get("declined"):
            return "declined"
        if refusal:
            if "starting" in saved:
                return "wait"
            conflict = """SELECT 1 FROM readings WHERE id=?1 OR (tip=?2 AND state<>'void')
                          UNION ALL SELECT 1 FROM reading_starts WHERE reading=?1 OR tip=?2
                          UNION ALL SELECT 1 FROM reading_successors WHERE tip=?2 LIMIT 1"""
            if db.execute(conflict, (order.removeprefix(readings.OURS), tip)).fetchone() or not absent(order):
                return "wait"
            saved["declined"] = refusal
        else:
            if "starting" in saved and (saved["starting"] > now - retry or not absent(order)):
                return "wait"
            saved["starting"] = now
        neighbours_list.keep(db, now, **{name: saved})
        return "declined" if refusal else "start"


class Delivery(NamedTuple):
    tip: str
    order: str
    thread: str
    previous: str
    writer: str


def unclaimed(state: Path, checks: Collection[Delivery]) -> set[str]:
    if not checks:
        return set()
    query = """WITH wanted AS (SELECT value ->> 0 AS tip, value ->> 1 AS id, value ->> 4 AS writer FROM json_each(?)),
                    used AS (SELECT tip FROM readings WHERE tip IN (SELECT tip FROM wanted)
                             UNION ALL SELECT h.tip FROM reading_hands h JOIN wanted w ON h.tip=w.tip WHERE h.thread<>w.writer)
               SELECT id FROM wanted WHERE tip NOT IN used AND id NOT IN (SELECT id FROM readings)
                 AND id NOT IN (SELECT id FROM wanted GROUP BY id HAVING count(*)>1)
                 AND NOT EXISTS (SELECT 1 FROM reading_starts s WHERE s.tip=wanted.tip OR s.reading=wanted.id)
                 AND NOT EXISTS (SELECT 1 FROM reading_successors s WHERE s.tip=wanted.tip)"""
    with migration_view.opened(readings.store(state)) as db:
        return {row[0] for row in db.execute(query, (json.dumps(list(checks)),))} if db else set()


def unused(state: Path, checks: Collection[Delivery]) -> list[Delivery]:
    free = unclaimed(state, checks)
    if not free:
        return []
    runs = "orchestration_v2_projection_runs"
    messages = "orchestration_v2_projection_messages"
    receipts = "orchestration_command_receipts"
    columns: dict[str, Mapping[str, str]] = {
        runs: dict.fromkeys(("thread_id", "status", "payload_json"), "TEXT") | {"ordinal": "INTEGER"},
        messages: dict.fromkeys(("message_id", "thread_id", "role", "payload_json"), "TEXT"),
        receipts: {"command_id": "TEXT"},
    }
    index = runs + "_thread_ordinal_idx"
    query = f"""SELECT k.value ->> 1 FROM json_each(?1) k
                CROSS JOIN {runs} r INDEXED BY {index} ON r.thread_id=k.value ->> 2
                JOIN {messages} m ON m.message_id=json_extract(r.payload_json,'$.userMessageId') AND m.thread_id=r.thread_id
                WHERE r.ordinal=(SELECT max(ordinal) FROM {runs} INDEXED BY {index} WHERE thread_id=r.thread_id)
                  AND r.status='completed' AND m.role='user' AND instr(json_extract(m.payload_json,'$.text'), k.value ->> 3)=1
                  AND NOT EXISTS (SELECT 1 FROM {receipts} WHERE command_id=?2 || (k.value ->> 1))
                  AND NOT EXISTS (SELECT 1 FROM {messages} WHERE message_id=?2 || (k.value ->> 1) || ':message')"""
    with t3_runs.table_reader(columns, {index: ("thread_id", "ordinal")}, functions=("json_extract", "instr", "max", "->>")) as db:
        found = {row[0] for row in db.execute(query, (json.dumps(list(checks)), readings.OURS))}
    found.intersection_update(free)
    return [check for check in checks if check.order in found]


def _scope(hand: Hand) -> Row | None:
    marks: Row | None = hand.about["piece"].get("mends")
    if marks is None or type(marks) is not dict or len(marks) != 2 or hand.tip not in marks:
        return None
    return marks


def readable(hand: Hand) -> bool:
    marks = _scope(hand)
    if not marks:
        return True
    integration: Row = hand.about.get("integration", {})
    if type(integration) is not dict or type(integration.get("parent", "")) is not str:
        return False
    previous: Row = integration.get("mends", {})
    return type(previous) is dict and all(
        type(group) is list and all(type(number) is str for number in group) for names in (previous, marks) for group in names.values()
    )


def _previous(hand: Hand) -> str:
    if hand.over or hand.about.get("integration") and not hand.next.get(RETURN):
        return ""
    return next((oid for oid in _scope(hand) or () if oid != hand.tip), "")


def _unstarted(hand: Hand, previous: str) -> bool:
    about = hand.about
    piece = about["piece"]
    checking = hand.next.get(RETURN) is True
    return (
        not hand.began
        and not hand.avoid
        and not hand.ends
        and not hand.causes
        and (not hand.next or checking)
        and about.keys() == (_FIELDS | {"integration"} if checking else _FIELDS)
        and about["merged"] == []
        and about["said"] == hand.at
        and all(about[key] for key in ("project", "ticket", "models", "provider"))
        and piece.keys() == set(Piece._fields)
        and piece["tip"] == hand.tip
        and type(piece["folder"]) is str
        and type(piece["repo"]) is str
        and piece["mends"] == {previous: [], hand.tip: []}
        and type(piece["older"]) is list
        and all(type(oid) is str for oid in piece["older"])
        and previous in piece["older"]
        and type(piece["unread"]) is dict
        and piece["unread"].get(previous) == [hand.tip]
    )


def _issued(state: Path, hands: Collection[Hand], pairs: dict[Key, str]) -> dict[Key, Row | None]:
    query = """WITH wanted AS (SELECT value ->> 1 AS tip FROM json_each(?1))
               SELECT k.value ->> 0, k.value ->> 1,
                      CASE WHEN NOT r.halted AND r.thread=k.value ->> 0 AND r.lead=k.value ->> 3 AND r.unit=k.value ->> 4
                             AND h.over>0 AND h.began=r.began AND h.next=''
                             AND json_valid(h.about) AND json_type(h.about, '$.order.' || r.id)='array'
                             AND json_valid(r.target) AND r.target ->> '$.providerInstanceId' <> '' AND r.target ->> '$.model' <> ''
                             AND k.value ->> 1 NOT IN (SELECT tip FROM reading_starts)
                             AND k.value ->> 1 NOT IN (SELECT tip FROM reading_successors)
                             AND k.value ->> 1 NOT IN (SELECT tip FROM readings WHERE tip IN wanted)
                             AND k.value ->> 1 NOT IN (SELECT tip FROM reading_hands WHERE tip IN wanted GROUP BY tip HAVING count(*)>1)
                           THEN h.about END
                 FROM json_each(?1) k CROSS JOIN readings r INDEXED BY readings_once ON r.tip=k.value ->> 2 AND r.state <> 'void'
                 LEFT JOIN reading_hands h ON h.thread=r.thread AND h.tip=r.tip AND h.unit=r.unit AND h.lead=r.lead
                WHERE r.state='fix' AND r.own GLOB 'integration:*'"""
    with migration_view.opened(readings.store(state)) as db:
        if not db:
            return {}
        args = json.dumps([[h.thread, h.tip, previous, "\t".join(h.lead), h.unit] for h in hands if (previous := pairs.get((h.thread, h.tip)))])
        return {(thread, tip): json.loads(raw) if raw else None for thread, tip, raw in db.execute(query, (args,))}


def _current(its: Known, hand: Hand, previous: str, original: Row) -> desk.Line | None:
    world, about = its.world, hand.about
    writer = world.here, hand.thread
    line = world.newest.get((writer, hand.unit))
    if not line or not review_repairs.submitted(its, hand):
        return None
    ownership = world.mark(f"own:{line.key}.{line.tip}")
    refusal = its.of(previous)
    checked = its.reviewed.get((hand.thread, previous))
    piece = about["piece"]
    plan = its.plan(hand.lead, hand.unit)
    if (
        ownership.seen != hand.at
        or ownership.over
        or line.original
        or not line.branch
        or line.at != hand.at
        or line.said != hand.at
        or line.ticket != about["ticket"]
        or any(piece[key] != getattr(line, key) for key in ("text", "unchecked", "file", "asked", "seen", "different"))
        or not refusal
        or not checked
        or not checked.integration
        or not checked.refusal
        or checked.integration != original["integration"]
        or checked.integration.get("tip") != previous
        or (refusal.writer, refusal.lead, refusal.unit, refusal.ticket, refusal.base) != (writer, hand.lead, hand.unit, line.ticket, piece["base"])
        or original["piece"]["folder"] != piece["folder"]
        or original["piece"]["mends"] != {previous: []}
        or any(original[key] != about[key] for key in ("models", "provider", "project", "ticket"))
        or refusal.model != f"{refusal.target['providerInstanceId']}/{refusal.target['model']}"
        or refusal.target.get("environmentId", refusal.reader[0]) != refusal.reader[0]
        or its.of(hand.tip)
        or its.successors.get(hand.tip)
        or world.trouble
        or its.stopped(hand.lead, hand.unit)
        or plan
        and (plan.lead != hand.lead or not plan.target or plan.joined)
        or writer in world.children
        or hand.lead in world.done
        or hand.lead in world.queue_held
        or hand.lead in world.moving
        or any(x.kind == desk.DONT and world.open(x) and (x.unit == hand.unit or writer in (world.now(x.sender), world.now(x.lead))) for x in world.asks)
        or any(
            x != line and x.ready and (x.tip == hand.tip or x.unit == hand.unit and desk.repo_of(world, x) == piece["repo"]) and not world.dealt(x)
            for x in world.lines
        )
    ):
        return None
    return line


def _check(state: Path, its: Known, hand: Hand, line: desk.Line, previous: str, words: Sequence[who_read.Word]) -> Hand | None:
    fields = hand.about["piece"]
    root = Path(fields["folder"])
    if not review_evidence.rooted(fields["folder"]) or root.resolve() != root or own_changes.identity(root) != fields["repo"]:
        return None
    head = own_changes.ask(root, "--no-replace-objects", "rev-parse", "--show-toplevel", "HEAD", "HEAD^@", "--abbrev-ref", "HEAD").splitlines()
    if head != [str(root), hand.tip, previous, line.branch]:
        return None
    base, commits, made = own_changes.began(root, line.branch, hand.tip)
    if not made or base != fields["base"] or sorted(commits - {hand.tip}) != fields["older"]:
        return None
    unread: Row = fields["unread"]
    if not unread.keys() <= commits - {hand.tip} or any(
        type(group) is not list or hand.tip not in group or not commits.issuperset(group) for group in unread.values()
    ):
        return None
    values: Row = {**fields, "folder": root, "older": frozenset(fields["older"])}
    piece = Piece(**values)
    mends: dict[str, list[str]] = {}
    proof: Row = {}
    needed, merged = landing.to_read(state, its, piece, mends=mends, integration=proof, checking=words)
    if merged or needed.keys() != mends.keys() or mends != piece.mends or not proof.get("returns") or proof["tip"] != previous:
        return None
    if hand.next and proof != hand.about.get("integration"):
        return None
    return hand._replace(about={**hand.about, "integration": proof})


def recover(state: Path, world: desk.World, hands: Collection[Hand], now: float) -> dict[Key, Hand | None]:
    pairs = {(h.thread, h.tip): previous for h in hands if (previous := _previous(h))}
    results: dict[Key, Hand | None] = {(h.thread, h.tip): None for h in hands if h.next.get(RETURN)}
    if not pairs:
        return results
    with suppress(*readings.broken()):
        issued = _issued(state, hands, pairs)
        if not issued:
            return results
        results.update(dict.fromkeys(issued))
        selected: dict[Key, Hand] = {}
        for hand in hands:
            key = hand.thread, hand.tip
            if issued.get(key) and _unstarted(hand, pairs[key]):
                selected[key] = hand
        if not selected:
            return results
        its = readings.known(state, world, now, {oid for h in selected.values() for oid in [h.tip, *h.about["piece"]["older"]]})
        writers = review_evidence.writer_projects({h.thread for h in selected.values()}, time.monotonic() + 1)
        offered = review_evidence.projects_here(state)
        folders = Counter(h.about["piece"]["folder"] for h in selected.values())
        working = t3_runs.working_in(folders.keys())
        words, silent = who_read.known(state, now)
        if silent:
            return results
        for key, hand in selected.items():
            with suppress(*readings.broken(), AttributeError):
                folder, project = hand.about["piece"]["folder"], hand.about["project"]
                if folders[folder] != 1 or working.get(folder) != [hand.thread] or (hand.thread, project, folder) not in writers:
                    continue
                if (project, hand.about["piece"]["repo"]) not in offered:
                    continue
                if (record := issued[key]) and (line := _current(its, hand, pairs[key], record)):
                    results[key] = _check(state, its, hand, line, pairs[key], words)
    return results


def matches(hand: Hand, checked: Hand) -> bool:
    return checked == hand._replace(about={**hand.about, "integration": checked.about["integration"]})


def requested(its: Known, hand: Hand, step: readings.Step) -> bool:
    place = step.place
    if not place or step.drops or step.gives_up or step.attempt != 1:
        return False
    plan = its.plan(hand.lead, hand.unit)
    if plan and plan.target != readings.ANY and not readings.matches({"environmentId": place.machine, **plan.target}, place):
        return False
    return not step.before or readings.matches({**step.before.target, "environmentId": step.before.reader[0]}, place)


def reserve(db: sqlite3.Connection, original: Hand, hand: Hand, order: Row, due: float) -> bool:
    query = """UPDATE reading_hands SET next=?8,due=?9,about=json_set(about,'$.integration',json(?1))
                WHERE thread=?2 AND tip=?3 AND unit=?4 AND lead=?5 AND at=?6 AND about=?7
                  AND NOT over AND NOT began AND next='' AND avoid='[]' AND ends='[]' AND causes='[]' AND due=?10 AND why=?11
                  AND NOT EXISTS (SELECT 1 FROM reading_hands WHERE tip=?3 AND thread<>?2)
                  AND NOT EXISTS (SELECT 1 FROM readings WHERE tip=?3 OR id=?12)
                  AND NOT EXISTS (SELECT 1 FROM reading_starts WHERE tip=?3 OR reading=?12)
                  AND NOT EXISTS (SELECT 1 FROM reading_hands WHERE next<>'' AND next ->> '$.id'=?12)
                  AND NOT EXISTS (SELECT 1 FROM reading_successors WHERE tip=?3)"""
    args = (
        json.dumps(hand.about["integration"]),
        hand.thread,
        hand.tip,
        hand.unit,
        "\t".join(hand.lead),
        hand.at,
        json.dumps(original.about),
        json.dumps(order),
        due,
        original.due,
        original.why,
        order["id"],
    )
    return db.execute(query, args).rowcount == 1
