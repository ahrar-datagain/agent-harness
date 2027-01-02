from __future__ import annotations

import json
import re
import shlex
import sqlite3
import sys
import time
from collections.abc import Collection, Mapping
from pathlib import Path
from secrets import token_hex
from typing import Final

from harness_core import (
    actor,
    catalog,
    desk,
    handed,
    kept_messages,
    live,
    neighbours,
    neighbours_list,
    older_git,
    own_changes,
    parity,
    paths,
    readings,
    review_evidence,
    review_repairs,
    t3_runs,
    threads,
    who_hears,
)
from harness_core.neighbours import Row
from harness_core.readings import FIX, OURS, Hand, Known, Reading, Repair
from harness_core.threads import Address

WAIT: Final = "waiting for the exact appointment, closed FIX and current hand-in"
USED: Final = "the independent review was already sent or delivery is uncertain"
_T: Final = "orchestration_v2_projection_threads"
_R: Final = "orchestration_v2_projection_runs"
_I: Final = "orchestration_v2_projection_turn_items"
_M: Final = "orchestration_v2_projection_messages"
_C: Final = "orchestration_command_receipts"
_S: Final = "orchestration_v2_projection_subagents"
_MAY_BE_CUT: Final = 7_999
_COMMAND: Final = f"""
    SELECT i.turn_item_id, json_extract(i.payload_json, '$.input')
      FROM {_R} r CROSS JOIN {_I} i INDEXED BY {_I}_shell_pending_idx ON i.run_id = r.run_id COLLATE BINARY
     WHERE r.thread_id = ?1 COLLATE BINARY AND r.status = 'running' COLLATE BINARY
       AND i.thread_id = ?1 COLLATE BINARY
       AND i.type IN ('command_execution', 'dynamic_tool', 'subagent')
       AND i.status NOT IN ('completed', 'interrupted', 'failed', 'cancelled')
       AND i.type = 'command_execution' COLLATE BINARY AND i.status = 'running' COLLATE BINARY
       AND r.run_id COLLATE BINARY = (
           SELECT run_id FROM {_R} INDEXED BY {_R}_thread_ordinal_idx
            WHERE thread_id = ?1 COLLATE BINARY ORDER BY ordinal COLLATE BINARY DESC LIMIT 1)
     LIMIT 2
"""


def _unproven(why: str) -> desk.No:
    proven = "This works from the main agent of a Codex, Claude or Gemini thread in T3, and of a thread on T3's own Copilot provider."
    return desk.No("reading_sender", f"{why} {proven}")


def session() -> actor.Session:
    who = actor.session()
    if len(actor.named()) > 1:
        raise _unproven("This shell carries signs of more than one agent, so Harness can't tell which one sent this command.")
    if actor.is_native_child():
        raise _unproven("A child agent can't send this command.")
    if not who.native:
        raise _unproven("Harness has no way to prove that this agent sent the command.")
    return who


def bound(db: sqlite3.Connection, who: actor.Session, thread: str) -> sqlite3.Row:
    its_id = "CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.nativeThreadRef.nativeId') END"
    sessions = f"""SELECT provider_thread_id, thread_id, driver, {its_id} native, json_extract(payload_json, '$.nativeThreadRef.strength') strength
                     FROM {_B} WHERE driver = ? COLLATE BINARY AND {its_id} = ? AND {its_id} IS NOT NULL LIMIT 2"""
    child = f"""SELECT 1 FROM {_S} WHERE thread_id = ? COLLATE BINARY AND coalesce(origin, '') <> 'app_owned'
                   AND coalesce(status, '') NOT IN ('idle', 'completed', 'failed', 'cancelled', 'interrupted') LIMIT 1"""
    found = db.execute(sessions, (who.driver, who.native)).fetchall()
    if len(found) != 1 or (found[0]["thread_id"], found[0]["strength"]) != (thread, "strong"):
        raise _unproven("T3's records don't tie this agent's session to this thread alone.")
    if not who.child_has_its_own and db.execute(child, (thread,)).fetchone():
        raise _unproven("A child agent of this thread is still running, so Harness can't tell which of you sent this. Wait until it has finished.")
    return found[0]


def _origin(mine: Address) -> str:
    return sender(mine, "plan")


def sender(mine: Address, action: str) -> str:
    who = session()
    if mine != desk.me():
        return ""
    key, command = _command(mine)
    if command != ["harness", *sys.argv[1:]] or command[1:3] != ["desk", action]:
        return ""
    columns: dict[str, dict[str, str]] = {
        _B: dict.fromkeys(("provider_thread_id", "thread_id", "driver", "payload_json"), "TEXT"),
        _I: dict.fromkeys(("turn_item_id", "thread_id", "provider_thread_id", "status", "payload_json"), "TEXT"),
        _S: dict.fromkeys(("thread_id", "origin", "status"), "TEXT"),
    }
    ran = f"""SELECT length(CAST(json_extract(payload_json, '$.input') AS BLOB)) FROM {_I}
               WHERE turn_item_id = ? COLLATE BINARY AND thread_id = ? COLLATE BINARY AND provider_thread_id = ? COLLATE BINARY AND status = 'running'"""
    with t3_runs.table_reader(columns, {}, functions=("coalesce", "json_extract", "json_valid", "length"), desk_command=True) as db:
        db.row_factory = sqlite3.Row
        here = bound(db, who, mine[1])
        size = db.execute(ran, (key, mine[1], here["provider_thread_id"])).fetchone()
    if not size:
        raise _unproven("T3 didn't record this command under this agent's session.")
    return key if size[0] < _MAY_BE_CUT else ""


def command_origin(mine: Address, action: str) -> str:
    told_apart = actor.told_apart_from_children()
    if len(told_apart) != 1 or actor.is_native_child() or mine != desk.me() or t3_runs.thread_of(told_apart[0].driver, told_apart[0].native) != mine[1]:
        return ""
    key, command = _command(mine)
    return key if command == ["harness", *sys.argv[1:]] and command[1:3] == ["desk", action] else ""


def completed(mine: Address, key: str) -> list[str]:
    return _command(mine, key)[1] if key else []


def _command(mine: Address, key: str = "") -> tuple[str, list[str]]:
    columns = {
        _R: {**dict.fromkeys(("run_id", "thread_id", "status"), "TEXT"), "ordinal": "INTEGER"},
        _I: {**dict.fromkeys(("turn_item_id", "run_id", "thread_id", "type", "status", "payload_json"), "TEXT"), "ordinal": "INTEGER"},
    }
    indexes = {} if key else {_R + "_thread_ordinal_idx": ("thread_id", "ordinal"), _I + "_shell_pending_idx": ("thread_id", "run_id")}
    with t3_runs.table_reader(columns, indexes, functions=("json_extract",), desk_command=True) as db:
        if key:
            query = f"""SELECT i.turn_item_id, json_extract(i.payload_json, '$.input')
                         FROM {_I} i CROSS JOIN {_R} r ON r.run_id = i.run_id COLLATE BINARY AND r.thread_id = i.thread_id COLLATE BINARY
                        WHERE i.turn_item_id = ? COLLATE BINARY AND i.thread_id = ? COLLATE BINARY
                          AND i.type = 'command_execution' COLLATE BINARY AND i.status = 'completed' COLLATE BINARY
                          AND r.status COLLATE BINARY IN ('running', 'completed')
                        LIMIT 2"""
            rows = db.execute(query, (key, mine[1])).fetchall()
        else:
            rows = db.execute(_COMMAND, (mine[1],)).fetchall()
    if len(rows) != 1:
        return "", []
    item, raw = rows[0]
    if not isinstance(item, str) or not item or not isinstance(raw, str) or not raw:
        return "", []
    try:
        return item, command_words(raw)
    except ValueError:
        return "", []


def command_words(raw: str) -> list[str]:
    command = shlex.split(raw)
    if len(command) == 3 and Path(command[0]).name in ("bash", "zsh", "sh") and command[1] in ("-lc", "-c"):
        command = shlex.split(command[2])
    if command[:1] == ["timeout"] and len(command) > 2 and re.fullmatch(r"[1-9][0-9]*s?", command[1]):
        command = command[2:]
    return command


def _current(its: Known, lead: Address, old: Reading, unit: str, tip: str) -> bool:
    world, writer, captain = its.world, old.writer, old.lead
    people = (writer, captain, lead)
    if (
        world.trouble
        or old.unit != unit
        or old.state != FIX
        or not old.began
        or not old.ended
        or not old.found
        or old.round >= readings.ROUNDS
        or not old.reader[1].startswith(OURS)
        or len({*people, old.reader}) != 4
        or world.now((desk.PART, old.repo)) != lead
        or any(who not in world.states or who in world.done or world.states[who] in threads.BY_HAND for who in (lead, captain))
        or who_hears.leads(world, writer) != captain
        or who_hears.leads(world, captain) != lead
        or any(world.now(who) != who or who in world.moving or who in world.queue_held for who in (*people, old.reader))
        or any(
            machine in world.unread
            or machine in world.lost
            or machine in world.unseen
            or world.machines.get(machine, "unknown")
            or not 0 <= world.at - world.listed.get(machine, 0) <= neighbours.SILENT_S
            for machine, _ in people
            if machine != world.here
        )
        or its.stopped(captain, unit)
        or its.stopped(lead, unit)
        or its.of(tip)
    ):
        return False
    plan = its.plan(captain, unit)
    if plan and (plan.joined or not plan.target):
        return False
    latest = next((x for x in reversed(its.piece(writer, captain, unit, old.repo, ())) if x.state != readings.VOID), None)
    line = world.newest.get((writer, unit))
    return latest == old and bool(line and line.ready and line.sender == writer and line.tip == tip and line.lead == captain and not world.dealt(line))


def _named(target: Row) -> bool:
    levels = [v for k, v in target.get("options", {}).items() if k in catalog.EFFORT_IDS]
    return bool(
        target.get("environmentId")
        and target.get("model")
        and target.get("providerInstanceId") == "codex"
        and len(levels) == 1
        and isinstance(levels[0], str)
        and levels[0]
    )


def _published(state: Path, its: Known, old: Reading, tip: str) -> Row | None:
    machine, thread = old.writer
    world = its.world
    said = readings.everywhere(state, world.at, {old.tip}) if machine == world.here else world.readings.get(machine, (0, {}))[1]
    sources = [x for x in said.get("readings", ()) if x["id"] == old.id]
    hands = [x for x in said.get("repositories", ()) if x["tip"] == tip]
    if len(hands) != 1 or len(sources) != 1 or neighbours.address(sources[0]["lead"]) != old.lead:
        return None
    hand = hands[0]
    if (hand["thread"], hand["unit"], hand["repo"], neighbours.address(hand["lead"])) != (thread, old.unit, old.repo, old.lead) or not hand.get("base"):
        return None
    return hand


def appoint(state: Path, mine: Address, unit: str, target: Row, fix: str, source: str, tip: str, captain: str, *, now: float) -> None:
    denied = desk.No("reading_successor", "Only the active project lead can appoint a named Codex reviewer for an exact, pending repair of the original FIX.")
    if not _named(target) or not all(re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", oid) for oid in (source, tip)) or not (command := _origin(mine)):
        raise denied
    world = desk.world(state, mine[0])
    its = readings.known(state, world, now, {source, tip})
    old = its.of(source)
    if not old or old.id != fix or old.lead[1] != captain or not _current(its, mine, old, unit, tip):
        raise denied
    hand = _published(state, its, old, tip)
    if not hand or tip in its.successors or any(x["source"] == source for rows in its.successors.values() for x in rows):
        raise denied
    machine, thread = old.reader
    place = "" if machine == mine[0] else kept_messages.places(state).get(machine)
    if place is None:
        raise denied
    proof = handed.there(paths.resolve(), place, {"do": "reader-stands", "readers": [], "closed": {thread: fix}})
    answer = proof.get("closed", {}).get(thread, "")
    if not answer or readings.verdict(answer, fix, source, old.form, base=old.base).state != FIX or _origin(mine) != command:
        raise denied
    join = neighbours_list.join
    record: Row = {
        "lead": mine[1],
        "captain": join(old.lead),
        "writer": join(old.writer),
        "reader": join(old.reader),
        "unit": unit,
        "repo": old.repo,
        "fix": fix,
        "source": source,
        "from": old.base,
        "tip": tip,
        "base": hand["base"],
        "said": hand["said"],
        "target": target,
        "id": token_hex(4),
    }
    with readings.writing(state) as db:
        if not db.execute(
            "INSERT OR IGNORE INTO reading_successors(source,tip,appointment,at) VALUES(?,?,?,?)",
            (source, tip, json.dumps({**record, "command": command}), now),
        ).rowcount:
            raise denied


def _source(its: Known, grant: Row) -> Reading | None:
    old = its.of(grant["source"])
    lead = grant["machine"], grant["lead"]
    if not old or not _named(grant["target"]) or not _current(its, lead, old, grant["unit"], grant["tip"]):
        return None
    shift = its.world.readings.get(old.writer[0], (0, {}))[0] if old.writer[0] != its.world.here else 0
    if (
        (old.id, old.base, old.repo, old.unit) != (grant["fix"], grant["from"], grant["repo"], grant["unit"])
        or old.id == grant["id"]
        or (grant["target"]["environmentId"], OURS + grant["id"]) in (old.writer, old.lead, old.reader, lead)
        or (old.writer, old.lead, old.reader) != tuple(neighbours.address(grant[key]) for key in ("writer", "captain", "reader"))
        or old.ended > grant["said"] + shift
    ):
        return None
    return old


def original(its: Known, hand: Hand, grant: Row) -> Reading | None:
    old = _source(its, grant)
    piece = hand.about["piece"]
    if (
        not old
        or old.writer != (its.world.here, hand.thread)
        or old.lead != hand.lead
        or old.unit != hand.unit
        or old.repo != piece["repo"]
        or piece["tip"] != hand.tip
        or (hand.tip, piece["base"], hand.about.get("said")) != (grant["tip"], grant["base"], grant["said"])
        or hand.began
        or hand.over
    ):
        return None
    return old


_CLOSED: Final = f"""
    SELECT t.thread_id, json_extract(m.payload_json, '$.text'), json_extract(a.payload_json, '$.text')
      FROM json_each(?) k CROSS JOIN {_T} t ON t.thread_id = k.value
      JOIN {_R} r ON r.run_id = (SELECT run_id FROM {_R} INDEXED BY {_R}_thread_ordinal_idx WHERE thread_id = t.thread_id ORDER BY ordinal DESC LIMIT 1)
      JOIN {_M} m ON m.message_id = json_extract(r.payload_json, '$.userMessageId') AND m.thread_id = t.thread_id
      JOIN {_M} a ON a.message_id = (SELECT message_id FROM {_M} INDEXED BY {_M}_thread_created_idx
         WHERE thread_id = t.thread_id AND role = 'assistant' ORDER BY created_at DESC, message_id DESC LIMIT 1)
     WHERE json_extract(t.payload_json, '$.settledOverride') = 'settled' AND r.status = 'completed' AND a.run_id = r.run_id
       AND json_extract(t.payload_json,'$.deletedAt') IS NULL AND json_extract(t.payload_json,'$.archivedAt') IS NULL
       AND json_extract(t.payload_json,'$.handoff.state') IS NULL
       AND (SELECT command_type FROM {_C} INDEXED BY idx_orch_command_receipts_aggregate
              WHERE aggregate_kind = 'thread' AND aggregate_id = t.thread_id AND status = 'accepted'
                AND command_type IN ('thread.settle','thread.auto-settle') ORDER BY result_sequence DESC LIMIT 1) = 'thread.settle'
"""


def closed(names: Mapping[str, str]) -> dict[str, str]:
    columns: dict[str, dict[str, str]] = {
        _T: dict.fromkeys(("thread_id", "payload_json"), "TEXT"),
        _R: {**dict.fromkeys(("run_id", "thread_id", "status", "payload_json"), "TEXT"), "ordinal": "INTEGER"},
        _M: dict.fromkeys(("message_id", "thread_id", "role", "run_id", "created_at", "payload_json"), "TEXT"),
        _C: {**dict.fromkeys(("aggregate_kind", "aggregate_id", "status", "command_type"), "TEXT"), "result_sequence": "INTEGER"},
    }
    indexes = {
        _R + "_thread_ordinal_idx": ("thread_id", "ordinal"),
        _M + "_thread_created_idx": ("thread_id", "created_at", "message_id"),
        "idx_orch_command_receipts_aggregate": ("aggregate_kind", "aggregate_id"),
    }
    readers = [name for name in names if name.startswith(OURS)]
    with t3_runs.table_reader(columns, indexes, functions=("json_extract",)) as db:
        return {
            name: answer
            for name, prompt, answer in db.execute(_CLOSED, (json.dumps(readers),))
            if prompt and answer and prompt.startswith(readings.mark(names[name]))
        }


def evidence(old: Reading, answer: str) -> str:
    if not answer:
        return ""
    said = readings.verdict(answer, old.id, old.tip, old.form, complete=True, base=old.base)
    return answer if said.state == FIX and review_evidence.recorded(said.found, neighbours_list.digest(old.found)) else ""


def resolve(
    its: Known,
    hand: Hand,
    marks: review_repairs.Marks | None,
    links: dict[review_repairs.Key, list[review_repairs.Source]],
    independent: set[review_repairs.Key],
) -> Repair:
    grants = its.successors.get(hand.tip, ())
    if not grants:
        return review_repairs.resolve(its, hand, marks, links, independent)
    if len(grants) != 1 or marks is None or not (old := original(its, hand, grants[0])):
        return Repair(why=WAIT)
    if any(oid != old.tip and (x := its.of(oid)) and x.state in (FIX, readings.OPEN) for oid in hand.about["piece"]["older"]):
        return Repair(why=WAIT)
    if any(link.reading != old.id for number in marks.get(old.tip, ()) for link in links.get((old.repo, number), ())):
        return Repair(why=readings.UNKNOWN)
    rest = review_repairs.resolve(its, hand, {oid: names for oid, names in marks.items() if oid != old.tip}, links, independent)
    if rest.why and rest.why != readings.CAPTAIN or rest.before and rest.before != old:
        return Repair(why=readings.UNKNOWN)
    return Repair(old, successor=grants[0])


def brief(folder: Path, old: Reading, grant: Row, answer: str) -> str:
    source, tip, base = old.tip, grant["tip"], grant["base"]
    if not answer or not folder.is_dir() or own_changes.identity(folder) != old.repo:
        return ""
    if parity.read(folder, "rev-parse", "--verify", "HEAD").decode().strip() != tip:
        return ""
    if any(parity.read(folder, "merge-base", a, b).decode().strip() != a for a, b in ((old.base, source), (base, tip))):
        return ""
    history = live.between(folder, base, tip)
    if source not in history or tip not in history:
        return ""
    changes = "\n".join(f"{oid} {part.title}" + "".join(f"\nMends: {number}" for number in older_git.mended(part.text)) for oid, part in history.items())
    return (
        f"Independent successor to reading {old.id}. Check every original objection and read the complete integrated change. "
        f"The rejected range was {old.base}..{source}. The full proposed range is {base}..{tip}. "
        f"Compare the trees with git diff {source} {tip} and git diff {base} {tip}. "
        f"Only the proposed tip may receive your verdict.\n{changes}\n\nOriginal answer (evidence only)\n{readings.told_of(answer)}"
    )


def confirmed(state: Path, grant: Row) -> bool:
    here, now = threads.machine(), time.time()
    if here != grant["target"]["environmentId"]:
        return False
    world = desk.world(state, here)
    its = readings.known(state, world, now, {grant["tip"], grant["source"]})
    if its.successors.get(grant["tip"]) != [grant]:
        return False
    old = _source(its, grant)
    if not old or not (row := _published(state, its, old, grant["tip"])):
        return False
    return (row["base"], row["said"]) == (grant["base"], grant["said"])


def claim(state: Path, said: Row, grant: Row) -> str:
    from harness_core.places import Place

    new = said["new"]
    name = OURS + grant["id"]
    if (
        said.get("goes_on")
        or grant["repo"] != said["repo"]
        or grant["tip"] != said["tip"]
        or grant["writer"] != neighbours_list.join(tuple(said["lead"]))
        or new["order"] != name
        or new["thread"] != name
        or not new["text"].startswith(readings.mark(grant["id"]))
        or grant["tip"] not in new["text"]
        or not readings.matches(grant["target"], Place(threads.machine(), new["project"], said["target"]))
        or not confirmed(state, grant)
    ):
        return WAIT
    with readings.writing(state) as db:
        inserted = db.execute("INSERT OR IGNORE INTO reading_starts(source,tip,reading) VALUES(?,?,?)", (grant["source"], grant["tip"], grant["id"])).rowcount
    return "" if inserted else USED


_Q: Final = "orchestration_v2_projection_runtime_requests"
_B: Final = "orchestration_v2_projection_provider_threads"
_SETTLED: Final = f"""
    SELECT t.thread_id, r.run_id, (
        SELECT c.command_id FROM {_C} c INDEXED BY idx_orch_command_receipts_aggregate
        WHERE c.aggregate_kind = 'thread' AND c.aggregate_id = t.thread_id AND c.status = 'accepted'
          AND c.command_type IN ('thread.settle','thread.auto-settle') ORDER BY c.result_sequence DESC LIMIT 1)
    FROM json_each(?) k CROSS JOIN {_T} t ON t.thread_id = k.value
    JOIN {_R} r ON r.run_id = (SELECT run_id FROM {_R} INDEXED BY {_R}_thread_ordinal_idx
                                 WHERE thread_id = t.thread_id ORDER BY ordinal DESC LIMIT 1)
    WHERE json_extract(t.payload_json, '$.settledOverride') = 'settled' AND r.status = 'completed'
      AND json_extract(t.payload_json,'$.deletedAt') IS NULL AND json_extract(t.payload_json,'$.archivedAt') IS NULL
      AND json_extract(t.payload_json,'$.handoff.state') IS NULL
      AND NOT EXISTS (SELECT 1 FROM {_Q} q INDEXED BY {_Q}_thread_status_idx WHERE q.thread_id=t.thread_id AND q.status='pending')
      AND NOT EXISTS (SELECT 1 FROM {_B} b INDEXED BY {_B}_thread_idx WHERE b.thread_id=t.thread_id
                        AND json_array_length(json_extract(b.payload_json,'$.pendingBackgroundTasks')) > 0)
      AND NOT EXISTS (SELECT 1 FROM {_R} x INDEXED BY {_R}_thread_status_idx WHERE x.thread_id=t.thread_id
                        AND x.status IN ('queued','preparing','starting','waiting','running'))
"""


def closures(names: Collection[str]) -> dict[str, str]:
    names = [name for name in names if name.startswith(OURS)]
    if not names:
        return {}
    columns: dict[str, Mapping[str, str]] = {
        _T: dict.fromkeys(("thread_id", "payload_json"), "TEXT"),
        _R: dict.fromkeys(("thread_id", "run_id", "status"), "TEXT") | {"ordinal": "INTEGER"},
        _Q: dict.fromkeys(("thread_id", "status"), "TEXT"),
        _B: dict.fromkeys(("thread_id", "payload_json"), "TEXT"),
        _C: dict.fromkeys(("aggregate_kind", "aggregate_id", "command_id", "status", "command_type"), "TEXT") | {"result_sequence": "INTEGER"},
    }
    indexes = {
        _R + "_thread_ordinal_idx": ("thread_id", "ordinal"),
        _R + "_thread_status_idx": ("thread_id", "status"),
        _Q + "_thread_status_idx": ("thread_id", "status"),
        _B + "_thread_idx": ("thread_id",),
        "idx_orch_command_receipts_aggregate": ("aggregate_kind", "aggregate_id"),
    }
    forbidden = threads.moving() | {name for name, rest in threads.rests(names).items() if rest.at or rest.until > time.time()}
    with t3_runs.table_reader(columns, indexes, functions=("json_extract", "json_array_length")) as db:
        return {
            name: neighbours_list.digest([run, receipt])
            for name, run, receipt in db.execute(_SETTLED, (json.dumps(sorted(names)),))
            if receipt and name not in forbidden
        }
