import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from secrets import token_hex
from typing import Final, NamedTuple, cast

from harness_core import (
    actor,
    desk,
    handed,
    kept_messages,
    migration_view,
    neighbours,
    paths,
    places_linked,
    readings,
    review_evidence,
    review_pending,
    review_repairs,
    review_successor,
    t3_runs,
    threads,
    who_hears,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.neighbours_list import digest, join
from harness_core.places_files import Stays
from harness_core.threads import Address

KEY: Final = "review_only"
WAIT: Final = "waiting for confirmation of this review order and the publication objections"
USED: Final = "checking delivery of the reserved review. The publication objections still apply"
_ISSUE: Final = "--publication-only"
_ALLOW: Final = "--allow-review"
_ACTION: Final = "review-only"
_PREFIX: Final = "review-only:"


def _active(world: desk.World, who: Address, repo: str) -> bool:
    return (
        who[0] == world.here
        and desk.is_thread(who)
        and world.now(who) == who
        and repo in world.repos.get(who, ())
        and who in world.states
        and world.began.get(who, 0) > 0
        and world.states[who] not in threads.BY_HAND
        and who not in world.done
        and who not in world.children
        and who not in world.moving
        and who not in world.queue_held
        and not world.trouble
        and not world.machines.get(world.here, "unknown")
    )


def _objections(world: desk.World, writer: Address, unit: str) -> list[desk.Ask]:
    return [
        x
        for x in world.asks
        if x.kind == desk.DONT and world.open(x) and (x.unit == unit or writer in (x.sender, x.lead, world.now(x.sender), world.now(x.lead)))
    ]


def _versions(asks: list[desk.Ask]) -> dict[str, str]:
    return {x.id: digest(x._replace(when=x.at, word=None)) for x in asks}


def _args(scope: Row, action: str) -> list[str]:
    return ["harness", "desk", _ACTION, *neighbours.address(scope["writer"]), scope["tip"], scope["order"], *sorted(scope["versions"]), action, digest(scope)]


def _appointed(state: Path, world: desk.World, writer: Address, captain: Address) -> bool:
    try:
        with migration_view.opened(desk.store(state)) as db:
            if not db:
                return False
            query = "SELECT thread, lead, at FROM desk_led WHERE thread IN (?,?)"
            rows = db.execute(query, (writer[1], captain[1])).fetchall()
        return len(rows) == 2 and all((person[1], join(world.led[person]), world.noted[person]) in rows for person in (writer, captain))
    except readings.broken():
        return False


def _current(state: Path, its: readings.Known, hand: readings.Hand) -> Row:
    pending = hand.next
    world, piece = its.world, hand.about["piece"]
    writer, captain = (world.here, hand.thread), hand.lead
    repo, unit = piece["repo"], hand.unit
    line = world.newest.get((writer, unit))
    asks = _objections(world, writer, unit)
    if not asks or not line or not review_repairs.submitted(its, hand):
        return {}
    lead = asks[0].lead
    named = _versions(asks)
    owner = world.now((desk.PART, repo))
    if (
        len(named) != len(asks)
        or len({writer, captain, lead}) != 3
        or not desk.is_thread(lead)
        or world.now(lead) != lead
        or not _active(world, writer, repo)
        or not _active(world, captain, repo)
        or who_hears.uncertain(world, writer, captain)
        or who_hears.uncertain(world, captain, lead)
        or who_hears.leads(world, captain) != lead
        or not world.titles.get(captain, ("", 0))[0].casefold().startswith("captain · ")
        or world.led.get(writer) != captain
        or world.led.get(captain) != lead
        or not _appointed(state, world, writer, captain)
        or any(x.writer in (writer, captain) and x.when > line.said for x in world.words)
        or (owner != lead and (owner != (desk.PART, repo) or lead[0] == world.here))
        or (owner == lead and who_hears.subject_captain(world, writer) != captain)
        or any(x.sender != captain or x.lead != lead or x.unit != unit or x.original or x.called or x.route != desk.FOLLOW for x in asks)
        or any(world.mark(x.id).over for x in asks)
        or line.original
        or not line.branch
        or line.at != hand.at
        or line.said != hand.about["said"]
        or line.ticket != hand.about["ticket"]
        or any(piece[k] != getattr(line, k) for k in ("text", "unchecked", "file", "asked", "seen", "different"))
        or any(x != line and x.ready and (x.tip == hand.tip or x.unit == unit) and not world.dealt(x) for x in world.lines)
        or its.of(hand.tip)
        or its.successors.get(hand.tip)
        or its.stopped(lead, unit)
    ):
        return {}
    record: Row | None = pending.get(KEY)
    if KEY in pending and (not record or type(record) is not dict or record.keys() != {"scope", "command"} or type(record.get("scope")) is not dict):
        return {}
    starts = _starts(its, captain, unit, record, record["scope"] if record else {}, writer=writer, since=pending["at"])
    if not starts:
        return {}
    place = pending["place"]
    order = {k: v for k, v in pending.items() if k not in (KEY, "waiting", "retry", "pinned")}
    prior = its.piece(writer, captain, unit, repo, piece["older"])
    plan = its.plan(captain, unit)
    scope: Row = {
        "writer": join(writer),
        "captain": join(captain),
        "lead": join(lead),
        "repo": repo,
        "unit": unit,
        "tip": hand.tip,
        "order": pending["id"],
        "machine": place["machine"],
        "project": place["project"],
        "versions": named,
        "hand": digest([line, hand.about, order, prior, plan, starts[writer], starts[captain]]),
        "binding": review_pending.binding(place["machine"], writer, repo, hand.tip, place["reservation"], place["target"], pending["new"]),
    }
    return scope if record is None or record["scope"] == scope else {}


def _local(state: Path, tip: str) -> tuple[readings.Hand, Row] | None:
    from harness_core import fresh_readers

    if not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", tip):
        return None
    checked = fresh_readers.reserved_review(state, tip)
    if not checked:
        return None
    go, hand = checked
    scope = _current(state, go.its, hand)
    if not scope:
        return None
    return hand, scope


def _issued(hand: readings.Hand, scope: Row) -> bool:
    record = hand.next.get(KEY, {})
    return bool(record and record["scope"] == scope and review_successor.completed(hand.lead, record["command"]) == _args(scope, _ISSUE))


def _authority(state: Path, scope: Row, record: Row | None = None) -> str:
    here = threads.machine()
    lead, writer = neighbours.address(scope["lead"]), neighbours.address(scope["writer"])
    repo, unit = scope["repo"], scope["unit"]
    if lead[0] != here:
        return ""
    world = desk.world(state, here)
    if world.now((desk.PART, repo)) != lead or not _active(world, lead, repo):
        return ""
    its = readings.known(state, world, time.time(), [scope["tip"]])
    asks = _objections(world, writer, unit)
    versions = _versions(asks)
    if (
        its.stopped(lead, unit)
        or its.of(scope["tip"])
        or its.successors.get(scope["tip"])
        or len(asks) != len(versions)
        or any(world.mark(name).over for name in scope["versions"])
        or any(scope["versions"].get(k) != v for k, v in versions.items())
    ):
        return ""
    claims = [x for x in world.heirs if x[1] == (desk.PART, repo)]
    if len(claims) != 1 or claims[0][2] != lead:
        return ""
    starts = _starts(its, lead, unit, record, scope)
    return digest([lead, starts[lead], claims]) if starts else ""


def _instruction(state: Path, scope: Row) -> bool:
    key = _PREFIX + digest(scope)
    with migration_view.opened(readings.store(state)) as db:
        record: Row | None = migration_view.kept(db, key).get(key) if db else None
    if not record or type(record) is not dict or record.keys() != {"command", "authority"} or not (authority := _authority(state, scope, record)):
        return False
    return bool(
        record.get("authority") == authority and review_successor.completed(neighbours.address(scope["lead"]), record["command"]) == _args(scope, _ALLOW)
    )


def _ask(state: Path, machine: str, action: str, **data: object) -> Row:
    request: Row = {"action": action, "machine": machine, "nonce": token_hex(12), **data}
    if machine == threads.machine():
        return answer(state, request)
    config = paths.resolve()
    query: Row = {"do": "reader-stands", "readers": [], KEY: request}
    route = kept_messages.places(state).get(machine)
    try:
        places_linked.check(machine)
        result = places_linked.read(config, machine, query) if route is None else handed.there(config, route, query)
        places_linked.check(machine)
    except Stays:
        return {}
    proof: Row = result.get(KEY, {})
    return proof if result.get("ok") is True and type(proof) is dict and proof.get("request") == digest(request) else {}


def _permitted(state: Path, scope: Row) -> bool:
    lead = neighbours.address(scope["lead"])
    return _ask(state, lead[0], "instruction", scope=scope).get("instruction") == digest(scope)


def _ready(state: Path, scope: Row) -> bool:
    expected = {k: scope[k] for k in ("writer", "repo", "project", "order", "tip")}
    return _ask(state, scope["machine"], "available", **expected).get("available") is True


def _available(state: Path, repo: str, project: str, order: str, tip: str, writer: Address) -> bool:
    if not re.fullmatch("[0-9a-f]{8}", order) or not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", tip):
        return False
    name = readings.OURS + order
    check = review_pending.Delivery(tip, order, name, "", writer[1] if writer[0] == threads.machine() else "")
    return (
        (project, repo) in review_evidence.projects_here(state)
        and review_pending.absent(name)
        and not review_pending.guarded(state, name)
        and order in review_pending.unclaimed(state, [check])
    )


def answer(state: Path, request: Row) -> Row:
    if request["machine"] != threads.machine() or not request.get("nonce"):
        return {}
    action = request["action"]
    reply: Row = {"request": digest(request)}
    if action == "authority":
        return {**reply, "authority": _authority(state, request["scope"])}
    if action == "instruction":
        scope = request["scope"]
        return {**reply, "instruction": digest(scope)} if _instruction(state, scope) else {}
    if action == "available":
        if _available(state, request["repo"], request["project"], request["order"], request["tip"], neighbours.address(request["writer"])):
            return {**reply, "available": True}
        return {}
    if action not in ("inspect", "deliver"):
        return {}
    current = _local(state, request["tip"])
    if not current:
        return {}
    hand, scope = current
    if hand.thread != request["writer"] or scope["order"] != request["order"] or not _issued(hand, scope):
        return {}
    if action == "inspect":
        return {**reply, "scope": scope}
    if request["stamp"] != digest(scope) or request["binding"] != scope["binding"] or not _permitted(state, scope):
        return {}
    if _local(state, hand.tip) != current or not _issued(hand, scope):
        return {}
    return {**reply, "delivery": request["stamp"]}


_P: Final = "orchestration_v2_projection_"
_RUNS: Final = _P + "runs"
_ACTORS: Final = _P + "provider_threads"
_ITEMS: Final = _P + "turn_items"
_ATTEMPTS: Final = _P + "run_attempts"
_NODES: Final = _P + "nodes"
_SCOPES: Final = _P + "checkpoint_scopes"
_EFFECTS: Final = {
    _ITEMS: ("run_id", "node_id"),
    _P + "messages": ("run_id", "node_id"),
    _P + "provider_turns": ("run_attempt_id", "node_id"),
    _P + "checkpoints": ("run_id", "node_id"),
    _P + "context_handoffs": ("target_run_id",),
    _P + "context_transfers": ("target_run_id",),
    _NODES: ("parent_node_id",),
    _SCOPES: ("parent_scope_id",),
}
_EVIDENCE: Final = {
    _ACTORS: "thread_id provider_thread_id provider_instance_id driver owner_node_id status updated_at payload_json",
    _RUNS: "thread_id run_id ordinal provider provider_instance_id provider_thread_id status requested_at completed_at payload_json",
    _ITEMS: "thread_id run_id node_id provider_thread_id provider_turn_id parent_item_id turn_item_id ordinal type status updated_at payload_json",
    _ATTEMPTS: "thread_id run_id attempt_id attempt_ordinal root_node_id provider provider_instance_id provider_thread_id provider_turn_id status payload_json",
    _NODES: "thread_id run_id node_id root_node_id parent_node_id kind provider_thread_id provider_turn_id runtime_request_id checkpoint_scope_id status started_at completed_at payload_json",
    _SCOPES: "thread_id run_id node_id scope_id parent_scope_id provider_thread_id kind ordinal_within_parent advances_app_run_count created_at payload_json",
    _P + "runtime_requests": "thread_id node_id",
    _P + "subagents": "thread_id run_id parent_node_id",
    _P + "plans": "thread_id run_id node_id",
}
_COLUMNS: Final = {
    **{table: dict.fromkeys(fields, "TEXT") for table, fields in _EFFECTS.items()},
    **{
        table: {
            key: "INTEGER" if key in ("ordinal", "attempt_ordinal", "ordinal_within_parent", "advances_app_run_count") else "TEXT" for key in fields.split()
        }
        for table, fields in _EVIDENCE.items()
    },
}
_INDEXES: Final = {
    _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
    _ITEMS + "_thread_type_idx": ("thread_id", "type", "status"),
    _ATTEMPTS + "_run_ordinal_idx": ("run_id", "attempt_ordinal"),
    _NODES + "_thread_run_idx": ("thread_id", "run_id"),
    _SCOPES + "_thread_idx": ("thread_id",),
    _P + "plans_thread_idx": ("thread_id",),
}
_NATIVE: Final = "CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.nativeThreadRef.nativeId') END"


def _unique(pairs: list[tuple[str, object]]) -> Row:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _payload(row: sqlite3.Row) -> Row:
    data: object = json.loads(row["payload_json"], object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise ValueError
    return cast(Row, data)


def _when(stamp: str) -> datetime:
    when = datetime.fromisoformat(stamp)
    if when.utcoffset() is None:
        raise ValueError
    return when


_RUN_IDS: Final = ("id", "threadId", "providerInstanceId", "providerThreadId", "activeAttemptId", "rootNodeId", "userMessageId")
_RUN_FIELDS: Final = {
    *_RUN_IDS,
    "ordinal",
    "status",
    "modelSelection",
    "queuePosition",
    "requestedAt",
    "startedAt",
    "completedAt",
    "checkpointId",
    "contextHandoffId",
}


def _selection(model: Row, instance: str) -> bool:
    if model.keys() - {"instanceId", "model", "options"} or model["instanceId"] != instance or not isinstance(model["model"], str) or not model["model"]:
        return False
    options: list[Row] = model.get("options", [])
    return (
        type(options) is list
        and all(
            type(o) is dict and o.keys() == {"id", "value"} and isinstance(o["id"], str) and o["id"] and type(o["value"]) in (bool, str, int) for o in options
        )
        and len({o["id"] for o in options}) == len(options)
    )


def _run(row: sqlite3.Row) -> Row:
    data = _payload(row)
    if not all(isinstance(data[k], str) and data[k].strip() for k in _RUN_IDS):
        raise ValueError
    if (
        type(data["ordinal"]) is not int
        or data["ordinal"] < 1
        or type(data["modelSelection"]) is not dict
        or not _selection(cast(Row, data["modelSelection"]), data["providerInstanceId"])
    ):
        raise ValueError
    expected = dict(
        id=row["run_id"],
        threadId=row["thread_id"],
        ordinal=row["ordinal"],
        status=row["status"],
        providerInstanceId=row["provider_instance_id"],
        providerThreadId=row["provider_thread_id"],
        requestedAt=row["requested_at"],
        completedAt=row["completed_at"],
    )
    if not expected.items() <= data.items() or row["provider"] != data["providerInstanceId"]:
        raise ValueError
    return data


def _unstarted(row: sqlite3.Row, attempt: sqlite3.Row, node: sqlite3.Row, scope: sqlite3.Row) -> bool:
    run = _run(row)
    if run.keys() != _RUN_FIELDS or run["status"] != "cancelled" or any(run[key] is not None for key in ("checkpointId", "startedAt", "contextHandoffId")):
        return False
    queue = run["queuePosition"]
    if queue is not None and (type(queue) is not int or queue < 0):
        return False
    end = run["completedAt"]
    if _when(run["requestedAt"]) > _when(end):
        return False
    root, provider = run["rootNodeId"], run["providerThreadId"]
    for part in (attempt, scope):
        if (part["run_id"], part["thread_id"], part["provider_thread_id"]) != (run["id"], run["threadId"], provider):
            return False
    common = dict(runId=run["id"], providerThreadId=provider)
    stopped = dict(**common, rootNodeId=root, status="cancelled", providerTurnId=None, startedAt=None, completedAt=end)
    a, n, s = _payload(attempt), _payload(node), _payload(scope)
    return (
        attempt["attempt_id"] == run["activeAttemptId"]
        and attempt["root_node_id"] == root
        and attempt["attempt_ordinal"] == 1
        and attempt["provider"] == attempt["provider_instance_id"] == run["providerInstanceId"]
        and attempt["provider_turn_id"] is None
        and attempt["status"] == "cancelled"
        and type(a["attemptOrdinal"]) is int
        and a == dict(**stopped, id=run["activeAttemptId"], attemptOrdinal=1, reason="initial", providerInstanceId=run["providerInstanceId"])
        and node["run_id"] == run["id"]
        and node["thread_id"] == run["threadId"]
        and node["provider_thread_id"] in (None, provider)
        and node["node_id"] == node["root_node_id"] == scope["node_id"] == root
        and node["status"] == "cancelled"
        and node["kind"] == "root_turn"
        and node["completed_at"] == end
        and node["checkpoint_scope_id"] in (None, scope["scope_id"])
        and all(node[k] is None for k in ("parent_node_id", "provider_turn_id", "runtime_request_id", "started_at"))
        and n["countsForRun"] is True
        and n
        == dict(
            **stopped,
            id=root,
            threadId=run["threadId"],
            parentNodeId=None,
            kind="root_turn",
            countsForRun=True,
            nativeItemRef=None,
            runtimeRequestId=None,
            checkpointScopeId=scope["scope_id"],
        )
        and bool(scope["scope_id"])
        and scope["parent_scope_id"] is None
        and scope["kind"] == "root_run"
        and scope["ordinal_within_parent"] == 0
        and scope["advances_app_run_count"] == 1
        and _when(run["requestedAt"]) <= _when(scope["created_at"]) <= _when(end)
        and type(s["ordinalWithinParent"]) is int
        and s["advancesAppRunCount"] is True
        and isinstance(s["cwd"], str)
        and bool(s["cwd"])
        and s
        == dict(
            **common,
            id=scope["scope_id"],
            threadId=run["threadId"],
            nodeId=root,
            parentScopeId=None,
            kind="root_run",
            ordinalWithinParent=0,
            advancesAppRunCount=True,
            cwd=s["cwd"],
            createdAt=scope["created_at"],
        )
    )


def _rows(db: sqlite3.Connection, table: str, where: str, *values: object) -> list[sqlite3.Row]:
    return db.execute(f"SELECT {', '.join(_COLUMNS[table])} FROM {table} WHERE {where}", values).fetchall()


def _unused(db: sqlite3.Connection, thread: str, later: list[sqlite3.Row]) -> list[sqlite3.Row]:
    ids = json.dumps([r["run_id"] for r in later])
    selected = "run_id IN (SELECT value FROM json_each(?))"
    attempts = _rows(db, _ATTEMPTS, selected, ids)
    nodes = _rows(db, _NODES, "thread_id=? AND " + selected, thread, ids)
    roots = json.dumps([n["node_id"] for n in nodes])
    scopes = _rows(db, _SCOPES, "thread_id=? AND (" + selected + " OR node_id IN (SELECT value FROM json_each(?)))", thread, ids, roots)
    if len(later) != len(attempts) or len(later) != len(nodes) or len(later) != len(scopes):
        raise ValueError
    by_attempt = {r["run_id"]: r for r in attempts}
    by_node = {r["run_id"]: r for r in nodes}
    by_scope = {r["run_id"]: r for r in scopes}
    evidence: list[sqlite3.Row] = []
    for run in later:
        key = run["run_id"]
        parts = by_attempt[key], by_node[key], by_scope[key]
        if not _unstarted(run, *parts):
            raise ValueError
        evidence.extend(parts)
    probes = {"run_id": 1, "target_run_id": 1, "run_attempt_id": 2, "node_id": 3, "parent_node_id": 3, "parent_scope_id": 4}
    linked = [
        f"SELECT 1 FROM {table} WHERE {field} IN (SELECT value FROM json_each(?{probes[field]}))" for table, fields in _EFFECTS.items() for field in fields
    ]
    linked.extend(
        (
            f"SELECT 1 FROM {_P}plans WHERE thread_id=?5 AND (run_id IN (SELECT value FROM json_each(?1)) OR node_id IN (SELECT value FROM json_each(?3)))",
            f"SELECT 1 FROM {_P}runtime_requests WHERE thread_id=?5 AND node_id IN (SELECT value FROM json_each(?3))",
            f"SELECT 1 FROM {_P}subagents WHERE thread_id=?5 AND (run_id IN (SELECT value FROM json_each(?1)) OR parent_node_id IN (SELECT value FROM json_each(?3)))",
        )
    )
    args = (
        ids,
        json.dumps([a["attempt_id"] for a in attempts]),
        roots,
        json.dumps([s["scope_id"] for s in scopes]),
        thread,
    )
    if db.execute(" UNION ALL ".join(linked) + " LIMIT 1", args).fetchone():
        raise ValueError
    return evidence


_PROVIDER_FIELDS: Final = frozenset(
    (
        "id driver providerInstanceId providerSessionId appThreadId ownerNodeId nativeThreadRef nativeConversationHeadRef status "
        "firstRunOrdinal lastRunOrdinal handoffIds forkedFrom pendingBackgroundTasks rollbackKeptBackgroundWork contextUsage nativeMetadata goal createdAt updatedAt"
    ).split()
)
_SHELL_FIELDS: Final = frozenset(
    (
        "id threadId runId nodeId providerThreadId providerTurnId nativeItemRef parentItemId ordinal status title startedAt completedAt updatedAt "
        "toolSurface toolIcon toolSource type input savedOutputPath description output outputOmitted outputIndicatesFailure monitor completionWake"
    ).split()
)


def _paired(provider: sqlite3.Row, native: str, run: Row) -> bool:
    who = _payload(provider)
    return (
        who.keys() <= _PROVIDER_FIELDS
        and who["appThreadId"] == provider["thread_id"] == run["threadId"]
        and who["ownerNodeId"] is provider["owner_node_id"] is None
        and who["id"] == provider["provider_thread_id"] == run["providerThreadId"]
        and who["providerInstanceId"] == provider["provider_instance_id"] == run["providerInstanceId"]
        and who["driver"] == "codex"
        and who["nativeThreadRef"] == dict(driver="codex", nativeId=native, strength="strong")
        and who["status"] == provider["status"]
        and who["status"] in ("idle", "active")
    )


def _live(shell: sqlite3.Row, run: Row) -> bool:
    if "manualContinuationOfRunId" in run:
        previous = run["manualContinuationOfRunId"]
        if not isinstance(previous, str) or not previous or previous != previous.strip() or previous == run["id"]:
            return False
    item = _payload(shell)
    return (
        _RUN_FIELDS <= run.keys() <= _RUN_FIELDS | {"workStartedAt", "manualContinuationOfRunId"}
        and run["status"] == "running"
        and run["queuePosition"] is None
        and run["completedAt"] is None
        and _when(run["requestedAt"]) <= _when(run["startedAt"])
        and ("workStartedAt" not in run or _when(run["requestedAt"]) <= _when(run["workStartedAt"]))
        and item.keys() <= _SHELL_FIELDS
        and item["status"] == shell["status"] == "running"
        and item["completedAt"] is None
        and item["threadId"] == run["threadId"]
        and item["runId"] == shell["run_id"] == run["id"]
        and item["providerThreadId"] == shell["provider_thread_id"] == run["providerThreadId"]
        and item["providerTurnId"] == shell["provider_turn_id"]
        and item["parentItemId"] == shell["parent_item_id"]
        and item["nodeId"] == shell["node_id"]
        and item["type"] == shell["type"]
        and item["id"] == shell["turn_item_id"]
        and isinstance(item["id"], str)
        and bool(item["id"].strip())
        and isinstance(item["input"], str)
        and review_successor.command_words(item["input"]) == ["harness", *sys.argv[1:]]
        and sys.argv[1:3] == ["desk", _ACTION]
    )


class _Interval(NamedTuple):
    run: str
    provider: str
    started: float
    ended: float


def _interval(db: sqlite3.Connection, who: Address, command: object, expected: list[str]) -> _Interval:
    if not isinstance(command, str) or not command.strip():
        raise ValueError
    (row,) = _rows(db, _ITEMS, "turn_item_id=? AND thread_id=? AND type='command_execution' AND status='completed'", command, who[1])
    item = _payload(row)
    start, end = _when(item["startedAt"]).timestamp(), _when(item["completedAt"]).timestamp()
    if (
        item["id"] != command
        or item["threadId"] != who[1]
        or item["runId"] != row["run_id"]
        or item["status"] != "completed"
        or item["type"] != "command_execution"
        or not row["provider_thread_id"]
        or item["providerThreadId"] != row["provider_thread_id"]
        or not isinstance(item["input"], str)
        or review_successor.command_words(item["input"]) != expected
        or not 0 < start < end <= time.time()
    ):
        raise ValueError
    return _Interval(row["run_id"], row["provider_thread_id"], start, end)


def _start_at(db: sqlite3.Connection, world: desk.World, who: Address, interval: _Interval | None, *, issuer: bool) -> float:
    latest = world.began[who]
    query = f"""SELECT {", ".join(_COLUMNS[_RUNS])} FROM {_RUNS} INDEXED BY {_RUNS}_thread_ordinal_idx
                WHERE thread_id=? ORDER BY ordinal DESC"""
    previous = 0
    newer = 0.0
    writer_start = 0.0
    for row in db.execute(query, (who[1],)):
        ordinal = row["ordinal"]
        if not isinstance(ordinal, int) or ordinal < 1 or previous and ordinal + 1 != previous:
            raise ValueError
        previous = ordinal
        run = _payload(row)
        if (
            run["status"] != row["status"]
            or run["id"] != row["run_id"]
            or run["threadId"] != who[1]
            or type(run["ordinal"]) is not int
            or run["ordinal"] != ordinal
        ):
            raise ValueError
        if run["requestedAt"] != row["requested_at"] or run["completedAt"] != row["completed_at"]:
            raise ValueError
        requested = _when(row["requested_at"]).timestamp()
        end = _when(row["completed_at"]).timestamp() if row["completed_at"] is not None else None
        if row["status"] == "cancelled" and run["startedAt"] is None:
            if "workStartedAt" in run or end is None or not 0 < requested <= end <= world.at:
                raise ValueError
            continue
        start = _when(run["startedAt"]).timestamp()
        if not 0 < requested <= start <= world.at or not newer and start != latest:
            raise ValueError
        if row["status"] == "running":
            if end is not None or newer:
                raise ValueError
        elif row["status"] not in ("completed", "failed", "cancelled", "interrupted") or end is None or not start <= end <= world.at:
            raise ValueError
        if newer and (start >= newer or end is None or end > newer):
            raise ValueError
        if writer_start:
            return writer_start
        if row["status"] in threads.BY_HAND:
            raise ValueError
        if interval is None:
            return start
        if start > interval.ended:
            newer = start
            continue
        if issuer:
            if (
                run["id"] != interval.run
                or row["status"] not in ("running", "completed")
                or run["providerThreadId"] != interval.provider
                or row["provider_thread_id"] != interval.provider
                or start > interval.started
                or (end is not None and end < interval.ended)
            ):
                raise ValueError
            return start
        if start >= interval.started:
            raise ValueError
        writer_start = newer = start
    if writer_start and previous == 1:
        return writer_start
    raise ValueError


def _starts(
    its: readings.Known, who: Address, unit: str, record: Row | None, scope: Row, *, writer: Address | None = None, since: float = 0
) -> dict[Address, float]:
    world = its.world
    try:
        table = _P + "threads"
        columns: dict[str, dict[str, str]] = {
            table: dict.fromkeys(("thread_id", "created_at", "archived_at", "deleted_at", "payload_json", "title"), "TEXT"),
            _RUNS: _COLUMNS[_RUNS],
            _ITEMS: _COLUMNS[_ITEMS],
        }
        with t3_runs.table_reader(
            columns, {_RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal")}, functions=("json_extract", "json_valid", "coalesce")
        ) as db:
            db.row_factory = sqlite3.Row
            people = (who, writer) if writer else (who,)
            available = db.execute(
                f"""SELECT t.thread_id,t.created_at,t.title FROM {table} t WHERE t.thread_id IN (SELECT value FROM json_each(?))
                AND t.archived_at IS NULL AND t.deleted_at IS NULL AND json_valid(t.payload_json)
                AND {threads.OPEN_THREAD} AND json_extract(t.payload_json,'$.settledAt') IS NULL
                AND json_extract(t.payload_json,'$.handoff') IS NULL""",
                (json.dumps([p[1] for p in people]),),
            )
            born = {
                row["thread_id"]: _when(row["created_at"]).timestamp()
                for row in available
                if threads.one_line(row["title"]) == world.titles[world.here, row["thread_id"]][0]
            }
            if any(not 0 < born[p[1]] <= world.began[p] for p in people):
                return {}
            interval = None
            if record is not None:
                if not isinstance(scope.get("writer"), str):
                    return {}
                interval = _interval(db, who, record["command"], _args(scope, _ISSUE if writer else _ALLOW))
                if since > interval.started or its.renewed(who, unit, plans=False) >= interval.started or any(born[p[1]] >= interval.started for p in people):
                    return {}
                for person in people:
                    if writer and not 0 < world.noted.get(person, 0) < interval.started:
                        return {}
                    if any(at >= interval.started and person in (before, after) for at, before, after in world.heirs):
                        return {}
            starts = {who: _start_at(db, world, who, interval, issuer=True)}
            if writer:
                starts[writer] = _start_at(db, world, writer, interval, issuer=False)
            return starts if all(born[person[1]] <= starts[person] for person in people) else {}
    except (*readings.broken(), OverflowError, RecursionError):
        return {}


class _Proof(NamedTuple):
    command: str
    records: tuple[sqlite3.Row, ...]


def _origin(mine: Address) -> _Proof | None:
    native = os.getenv("CODEX_THREAD_ID")
    if not native or not native.strip() or actor.is_native_child() or mine != desk.me():
        return None
    thread = mine[1]
    try:
        with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=("json_valid", "json_extract")) as db:
            db.row_factory = sqlite3.Row
            (provider,) = _rows(db, _ACTORS, f"driver='codex' AND {_NATIVE} IS NOT NULL AND {_NATIVE}=? LIMIT 2", native)
            (active,) = _rows(db, _RUNS, "thread_id=? AND status NOT IN ('completed','failed','cancelled','interrupted','rolled_back') LIMIT 2", thread)
            (shell,) = _rows(
                db, _ITEMS, "thread_id=? AND type='command_execution' AND status NOT IN ('completed','failed','cancelled','interrupted') LIMIT 2", thread
            )
            run = _run(active)
            if not _paired(provider, native, run) or not _live(shell, run):
                return None
            head, *later = _rows(db, _RUNS, "thread_id=? AND ordinal>=? ORDER BY ordinal", thread, active["ordinal"])
            if head != active or any(r["ordinal"] != active["ordinal"] + i for i, r in enumerate(later, 1)):
                return None
            parts = _unused(db, thread, later) if later else []
            return _Proof(shell["turn_item_id"], (provider, active, shell, *later, *parts))
    except HarnessError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError:
        return None


def decide(state: Path, mine: Address, origin: str, writer: str, tip: str, order: str, ids: list[str], issue: str, allow: str) -> Row:
    from harness_core import fresh_readers

    denied = desk.No("reading_objection", "The exact reservation, objections, authority or completed command could not be verified. No decision was made.")
    if (
        not ids
        or ids != sorted(set(ids))
        or not all(re.fullmatch("[0-9a-f]{6}", name) for name in ids)
        or not re.fullmatch(r"[\w-]{1,64}", origin)
        or not desk.is_thread((origin, writer))
        or not re.fullmatch("[0-9a-f]{8}", order)
        or not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", tip)
    ):
        raise denied
    if issue and allow:
        raise denied
    if origin == mine[0]:
        if not (current := _local(state, tip)):
            raise denied
        hand, scope = current
        if mine != hand.lead and not _issued(hand, scope):
            raise denied
    else:
        scope = _ask(state, origin, "inspect", writer=writer, tip=tip, order=order).get("scope", {})
    if not scope or (join((origin, writer)), tip, order, sorted(ids)) != (scope["writer"], scope["tip"], scope["order"], sorted(scope["versions"])):
        raise denied
    captain = neighbours.address(scope["captain"])
    lead = neighbours.address(scope["lead"])
    authority = _authority(state, scope) if mine == lead else ""
    if mine != captain and not authority:
        raise denied
    if not issue and not allow:
        return scope
    action = _ISSUE if issue else _ALLOW
    proof = _origin(mine)
    if not proof or ["harness", *sys.argv[1:]] != _args(scope, action) or (issue or allow) != digest(scope):
        raise denied
    if issue:
        if mine != captain or not _ask(state, lead[0], "authority", scope=scope).get("authority") or not _ready(state, scope):
            raise denied
        checked = fresh_readers.reserved_review(state, tip)
        if not checked or _origin(mine) != proof:
            raise denied
        go, hand = checked
        if KEY in hand.next or _current(state, go.its, hand) != scope:
            raise denied
        record = {"scope": scope, "command": proof.command}
        if not go.save_place(hand, {**hand.next, KEY: record}, WAIT, go.now):
            raise denied
    else:
        if mine != lead or not authority or _authority(state, scope) != authority or _origin(mine) != proof:
            raise denied
        record = {"authority": authority, "command": proof.command}
        with readings.writing(state) as db:
            if not db.execute("INSERT OR IGNORE INTO kept(name,at,said) VALUES(?,?,?)", (_PREFIX + digest(scope), time.time(), json.dumps(record))).rowcount:
                raise denied
    return scope


def prepare(state: Path, hand: readings.Hand) -> Row:
    record = hand.next[KEY]
    scope = record["scope"]
    if _local(state, hand.tip) != (hand, scope) or not _issued(hand, scope) or not _permitted(state, scope):
        return {}
    if not _ready(state, scope):
        return {}
    if _local(state, hand.tip) != (hand, scope) or not _issued(hand, scope):
        return {}
    return {KEY: digest(scope)}


def claim(state: Path, said: Row, launch: Row, stamp: str) -> bool:
    machine = threads.machine()
    writer = (str(said["lead"][0]), str(said["lead"][1]))
    tip, repo, project = said["tip"], said["repo"], launch["project"]
    name = launch["order"]
    order = name.removeprefix(readings.OURS)
    if (
        name != readings.OURS + order
        or launch["thread"] != name
        or said["mark"] != readings.mark(order)
        or not _available(state, repo, project, order, tip, writer)
    ):
        return False
    binding = review_pending.binding(machine, writer, repo, tip, said["reservation"], said["target"], launch)
    receipt = _ask(state, writer[0], "deliver", tip=tip, writer=writer[1], order=order, stamp=stamp, binding=binding)
    if not stamp or receipt.get("delivery") != stamp:
        return False
    with readings.writing(state) as db:
        if not _available(state, repo, project, order, tip, writer):
            return False
        source = _PREFIX + stamp + ":" + digest([project, launch["text"]])
        if not db.execute("INSERT OR IGNORE INTO reading_starts(source,tip,reading) VALUES(?,?,?)", (source, tip, order)).rowcount:
            return False
        guarded = {"scope": binding, "permit": "", KEY: stamp}
        db.execute("INSERT INTO kept(name,at,said) VALUES(?,?,?)", ("placement:" + name, time.time(), json.dumps(guarded)))
    return True


def received(state: Path, found: Row) -> None:
    if not found:
        return
    with migration_view.opened(readings.store(state)) as db:
        if not db or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='reading_starts'").fetchone():
            return
        sql = """SELECT reading, source FROM json_each(?) n CROSS JOIN reading_starts ON reading=n.value WHERE source GLOB 'review-only:*'"""
        rows = db.execute(sql, (json.dumps([k.removeprefix(readings.OURS) for k in found]),))
        proofs = {readings.OURS + order: source.removeprefix(_PREFIX).partition(":") for order, source in rows}
    if proofs:
        for name, project, _, _, _, run, ordinal, _, _, asked, prompt, *_ in review_evidence.returned(set(proofs)):
            stamp, _, issued = proofs[name]
            if ordinal == 1 and run == asked and issued == digest([project, prompt]):
                found[name][KEY] = stamp


def scoped(permit: Row | None) -> bool:
    return type(permit) is dict and KEY in permit
