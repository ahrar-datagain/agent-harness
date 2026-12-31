import json
import re
import sys
import time
from pathlib import Path
from secrets import token_hex
from typing import Final

from harness_core import (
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
    threads,
    who_hears,
)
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


def _current(its: readings.Known, hand: readings.Hand) -> Row:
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
    place = pending["place"]
    order = {k: v for k, v in pending.items() if k not in (KEY, "waiting", "retry", "pinned")}
    prior = its.piece(writer, captain, unit, repo, piece["older"])
    plan = its.plan(captain, unit)
    return {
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
        "hand": digest([line, hand.about, order, prior, plan, world.began.get(writer), world.began.get(captain)]),
        "binding": review_pending.binding(place["machine"], writer, repo, hand.tip, place["reservation"], place["target"], pending["new"]),
    }


def _local(state: Path, tip: str) -> tuple[readings.Hand, Row] | None:
    from harness_core import fresh_readers

    if not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", tip):
        return None
    checked = fresh_readers.reserved_review(state, tip)
    if not checked:
        return None
    go, hand = checked
    scope = _current(go.its, hand)
    if not scope:
        return None
    return hand, scope


def _issued(hand: readings.Hand, scope: Row) -> bool:
    record = hand.next.get(KEY, {})
    return bool(record and record["scope"] == scope and review_successor.completed(hand.lead, record["command"]) == _args(scope, _ISSUE))


def _authority(state: Path, scope: Row) -> str:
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
    return digest([lead, world.began[lead], claims]) if len(claims) == 1 and claims[0][2] == lead else ""


def _instruction(state: Path, scope: Row) -> bool:
    authority = _authority(state, scope)
    if not authority:
        return False
    key = _PREFIX + digest(scope)
    with migration_view.opened(readings.store(state)) as db:
        record = migration_view.kept(db, key).get(key) if db else None
    return bool(
        record and record["authority"] == authority and review_successor.completed(neighbours.address(scope["lead"]), record["command"]) == _args(scope, _ALLOW)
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
    if mine != captain and (mine != lead or not _authority(state, scope)):
        raise denied
    if not issue and not allow:
        return scope
    action = _ISSUE if issue else _ALLOW
    command = review_successor.command_origin(mine, _ACTION)
    if not command or ["harness", *sys.argv[1:]] != _args(scope, action) or (issue or allow) != digest(scope):
        raise denied
    if issue:
        if mine != captain or not _ask(state, lead[0], "authority", scope=scope).get("authority") or not _ready(state, scope):
            raise denied
        checked = fresh_readers.reserved_review(state, tip)
        if not checked or review_successor.command_origin(mine, _ACTION) != command:
            raise denied
        go, hand = checked
        if KEY in hand.next or _current(go.its, hand) != scope:
            raise denied
        record = {"scope": scope, "command": command}
        if not go.save_place(hand, {**hand.next, KEY: record}, WAIT, go.now):
            raise denied
    else:
        authority = _authority(state, scope)
        if mine != lead or not authority or review_successor.command_origin(mine, _ACTION) != command:
            raise denied
        record = {"authority": authority, "command": command}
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
