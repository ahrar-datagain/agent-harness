import json
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from functools import cached_property, partial
from itertools import chain
from pathlib import Path
from secrets import token_hex
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    desk,
    files,
    goes_on,
    handed,
    kept_messages,
    landing,
    migration_view,
    move_t3,
    neighbours,
    neighbours_list,
    older_linked,
    packet,
    paths,
    places,
    places_linked,
    reading_order,
    readings,
    ready_hand,
    review_archive,
    review_evidence,
    review_objections,
    review_pending,
    review_repairs,
    review_replacement,
    review_successor,
    review_withdrawn,
    t3_runs,
    threads,
    who_hears,
    who_read,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.places import Place
from harness_core.places_files import Stays
from harness_core.readings import FIX, GO, OPEN, ORIGINAL, VOID, Hand, Known, Piece, Reading, Verdict
from harness_core.review_older import Proof as OlderProof
from harness_core.threads import Address

BEGINS_S: Final = 120
AGAIN_S: Final = 60
GONE_S: Final = 600
SHORT_S: Final = 5
LOOK_S: Final = 10
STUCK_S: Final = 3600
AT_ONCE: Final = 4
KEPT_S: Final = readings.KEPT_S
SHORT: Final = 12
WAITING: Final = "waiting for the required provider"
UNCONFIRMED: Final = "waiting for the original machine to confirm whether this review started"
TAKES_OVER: Final = "From the harness: another reader has taken this reading over."

FIRST: Final = "first"
HUNG: Final = "hung"
UNNAMED, UNSENT, NEVER, FAILED, SILENT, GONE = (
    "unnamed",
    "unsent",
    "never",
    "failed",
    "silent",
    "gone",
)
CAUSES: Final = {
    "no_room": "no reader had room",
    UNNAMED: "nobody was named to read it",
    HUNG: "its lead has given up the one before, who said nothing",
    UNSENT: "its reader was never started",
    NEVER: "its reader didn't begin",
    FAILED: "its reader ended with an error",
    SILENT: "its reader ended without a verdict",
    GONE: "the machine of its reader was gone",
}


def _hand(row: Sequence[Any]) -> Hand:
    thread, tip, unit, lead, at, about, began, over, due, next_, avoid, ends, causes, why = row
    return Hand(
        *(thread, tip, unit, neighbours.address(lead), at, json.loads(about), began, over, due),
        *(json.loads(next_) if next_ else {}, json.loads(avoid), json.loads(ends), json.loads(causes), why),
    )


_COLUMNS: Final = "thread, tip, unit, lead, at, about, began, over, due, next, avoid, ends, causes, why"


def _hands(state: Path, where: str, *more: object) -> list[Hand]:
    with migration_view.opened(readings.store(state)) as db:
        if not db or not db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'reading_hands'").fetchone():
            return []
        ask = f"SELECT {_COLUMNS} FROM reading_hands WHERE {where}"
        return [_hand(row) for row in db.execute(ask, more)]


def original(state: Path, writer: str, tip: str) -> Hand:
    rows = _hands(state, "thread = ? AND tip = ?", writer, tip)
    if len(rows) != 1:
        raise desk.No("return_unknown", readings.UNKNOWN)
    return rows[0]


def _notes(state: Path, hand: Hand, *, receiving: bool = False, **new: object) -> Hand:
    raw = {key: json.dumps(value) if key in ("next", "avoid", "ends", "causes", "about") else value for key, value in new.items()}
    if new.get("next") == {}:
        raw["next"] = ""
    where = "thread = ? AND tip = ?"
    args = [*raw.values(), hand.thread, hand.tip]
    if receiving:
        where += " AND unit = ? AND coalesce(about ->> '$.said', at) = ? AND NOT over"
        args.extend((hand.unit, hand.about.get("said", hand.at)))
    with readings.writing(state) as db:
        updated = db.execute(f"UPDATE reading_hands SET {', '.join(f'{key} = ?' for key in raw)} WHERE {where}", args)
        if receiving and not updated.rowcount:
            return hand
    return hand._replace(**cast(dict[str, Any], new))


def _hold_failed_hosts(db: sqlite3.Connection, holds: Sequence[tuple[str, str, str, str]], now: float) -> dict[tuple[str, str], list[list[Any]]]:
    if not holds:
        return {}
    ask = """UPDATE reading_hands SET avoid = json_insert(
                 (SELECT json_group_array(json(old.value)) FROM json_each(avoid) old
                   WHERE old.value ->> 2 IS NOT NULL OR (old.value ->> 0, old.value ->> 1) IS NOT (h.value ->> 2, h.value ->> 3)),
                 '$[#]', json_array(h.value ->> 2, h.value ->> 3, NULL, json(?)))
               FROM json_each(?) h WHERE thread = h.value ->> 0 AND tip = h.value ->> 1 AND over = 0
               RETURNING thread, tip, avoid"""
    return {(thread, tip): json.loads(avoid) for thread, tip, avoid in db.execute(ask, (json.dumps(now), json.dumps(holds)))}


def _source(here: str, project: str, one: Reading) -> str:
    return json.dumps([here, project, one.repo, one.tip, one.writer, one.id])


def details(mine: Address, piece: Piece, models: Sequence[Sequence[object]], now: float, ticket: str, merged: Collection[str], integration: Row | None) -> Row:
    project = threads.about(mine[1])[0]
    about: Row = {
        **({"integration": integration} if integration else {}),
        "said": now,
        "merged": sorted(merged),
        "piece": {**piece._asdict(), "folder": str(piece.folder), "older": sorted(piece.older)},
        "provider": readings.thread_provider(mine[1], now),
        "models": models,
        "project": project,
        "ticket": ticket,
    }
    return about


def keeps(
    state: Path,
    mine: Address,
    lead: Address,
    unit: str,
    piece: Piece,
    models: Sequence[Sequence[object]],
    now: float,
    ticket: str = "",
    merged: Collection[str] = (),
    *,
    integration: Row | None = None,
    shared: Reading | None = None,
    attempt: ready_hand.Attempt | None = None,
    again: bool = False,
) -> None:
    about = details(mine, piece, models, now, ticket, merged, integration)
    project = about["project"]
    with ready_hand.saving(state, attempt, about, again) as db:
        if again:
            db.execute(
                "INSERT INTO reading_hands(thread,tip,unit,lead,at,about) VALUES(?,?,?,?,?,?)",
                (mine[1], piece.tip, unit, "\t".join(lead), now, json.dumps(about)),
            )
            return
        if shared:
            if not project or shared.state != OPEN or shared.repo != piece.repo or shared.tip != piece.tip:
                raise desk.No("reading_unconfirmed", readings.UNKNOWN)
            source = about["sharing"] = _source(mine[0], project, shared)
            db.execute(
                """INSERT OR IGNORE INTO reading_shares(thread, tip, unit, lead, at, source)
                   SELECT thread, tip, unit, lead, coalesce(about ->> '$.said', at), ? FROM reading_hands
                   WHERE thread=? AND tip=? AND NOT over AND next='' AND ends='[]' AND about ->> '$.sharing' IS NULL
                     AND about ->> '$.piece.repo'=? AND about ->> '$.project'=?
                     AND coalesce(about ->> '$.said', at) BETWEEN ? AND ?""",
                (source, mine[1], piece.tip, piece.repo, project, shared.when, now),
            )
            db.execute(
                """INSERT INTO reading_shares(thread,tip,unit,lead,at,source) VALUES(?,?,?,?,?,?)
                   ON CONFLICT(thread,tip,unit) DO UPDATE SET lead=excluded.lead, at=excluded.at, source=excluded.source
                   WHERE excluded.at >= reading_shares.at""",
                (mine[1], piece.tip, unit, "\t".join(lead), now, source),
            )
        db.execute(
            """DELETE FROM reading_shares WHERE (thread,tip,unit) IN
               (SELECT thread,tip,unit FROM reading_shares WHERE at < ? ORDER BY at LIMIT ?)""",
            (now - desk.KEPT_S, readings.MOST),
        )
        db.execute(
            """UPDATE reading_hands SET over = ? WHERE thread = ? AND unit = ? AND tip <> ? AND over = 0
                AND NOT EXISTS (SELECT 1 FROM reading_shares s WHERE s.thread=reading_hands.thread AND s.tip=reading_hands.tip
                                AND s.source=reading_hands.about ->> '$.sharing' AND s.unit<>reading_hands.unit)
                AND NOT EXISTS (SELECT 1 FROM readings r WHERE r.tip = reading_hands.tip AND r.thread = reading_hands.thread AND r.state = 'open' AND r.began > 0)""",
            (now, mine[1], unit, piece.tip),
        )
        saved = db.execute(
            """INSERT INTO reading_hands(thread, tip, unit, lead, at, about) VALUES(?, ?, ?, ?, ?, ?)
               ON CONFLICT(thread, tip) DO UPDATE SET unit = excluded.unit, lead = excluded.lead,
                 about = CASE WHEN reading_hands.about -> '$.retired' IS NOT NULL AND NOT reading_hands.began
                              THEN json_set(excluded.about, '$.retired', reading_hands.about -> '$.retired')
                              ELSE json_set(excluded.about, '$.order', reading_hands.about -> '$.order') END,
                 over = 0, due = 0, why = CASE WHEN reading_hands.about -> '$.retired' IS NOT NULL THEN '' ELSE reading_hands.why END
               WHERE reading_hands.began OR json_type(reading_hands.about,'$.integration.returns') IS NULL
                  OR (reading_hands.ends='[]' AND reading_hands.next='' AND reading_hands.over < excluded.at
                      AND (NOT reading_hands.over OR reading_hands.about -> '$.retired' IS NOT NULL)
                      AND (reading_hands.about -> '$.retired' IS NULL OR
                           (reading_hands.lead=excluded.lead AND reading_hands.unit=excluded.unit AND excluded.about -> '$.integration.returns' IS NOT NULL)))""",
            (mine[1], piece.tip, unit, "\t".join(lead), now, json.dumps(about)),
        )
        if not saved.rowcount:
            raise desk.No("reading_reserved", f"The previous order remains reserved. Check `harness readings --reservation {piece.tip}` before retrying.")
        db.execute(
            """DELETE FROM reading_hands WHERE at < ?1
                AND (about ->> '$.sharing' IS NULL OR about ->> '$.said' < ?1)
                AND (began OR (ends='[]' AND next='') OR json_type(about,'$.integration.returns') IS NULL)
                AND (thread,tip) NOT IN (
                SELECT thread,tip FROM readings WHERE at >= ?1 AND own GLOB 'replacement:*')""",
            (now - KEPT_S,),
        )


def _untracked_first(pending: Row) -> bool:
    return (
        not pending.get("fresh")
        and not pending.get("successor")
        and not pending.get("goes_on")
        and not pending.get("old")
        and pending.get("code") == FIRST
        and pending.get("attempt") == 1
    )


def _legacy_first(hand: Hand) -> bool:
    return (
        _untracked_first(hand.next)
        and hand.next.get("round") == 1
        and not hand.next.get(review_pending.RETURN)
        and not hand.about.get("retired")
        and not hand.about.get("integration")
        and not hand.ends
        and not hand.began
        and not hand.over
    )


def _piece(hand: Hand) -> Piece:
    its: Row = {**hand.about["piece"]}
    its |= {"folder": Path(its["folder"]), "older": frozenset(its["older"])}
    its["around"] = tuple((what, tuple(names)) for what, names in its["around"])
    return Piece(**its)


def asks(
    config: paths.HarnessPaths, its: Known, hand: Hand, now: float, *, full_desk: bool = False, clock: Callable[[], float] | None = None
) -> Callable[[Row, set[str], Reading | None], Place]:
    about = hand.about
    models = about.get("models")
    if models is None:
        from harness_core import consult

        folder = _piece(hand).folder
        if not folder.is_dir():
            models = [[*spec, None, dict[str, Any]()] for spec in about["may"]]
        else:
            levels = {(x.providerInstanceId, x.model, x.line.lower()): [x.effort, x.options] for x in consult.load_policy(folder).allowed_models}
            models = [[*spec, *levels[tuple(spec[:3])]] for spec in about["may"] if tuple(spec[:3]) in levels]
    renewed = its.renewed(its.world.now(hand.lead), hand.unit)
    failed = (
        (one.reader[0], one.target["providerInstanceId"], 0.0 if one.why == readings.FULL else None, one.ended)
        for one in its.readings
        if one.state == VOID and (one.why == readings.FULL or one.tip == hand.tip and one.why in readings.TRANSIENT)
    )
    avoid: dict[tuple[str, str], float] = {}
    for machine, who, until, at in chain(hand.avoid, failed):
        if machine and until is None:
            if at >= renewed:
                avoid[machine, who] = float("inf")
        elif not machine or not until or until > now:
            key = machine, who
            avoid[key] = max(avoid.get(key, 0), at if not until and at > 0 else float("inf"))

    if full_desk:
        with neighbours.opened(config.state) as db:
            if db:
                avoid.update({(machine, ""): now for machine in neighbours_list.placement(db).routes})

    def place(prefer: Row, barred: set[str], old: Reading | None) -> Place:
        if old and (old.reader[0] != prefer.get("environmentId") or old.repo != about["piece"]["repo"]):
            return Place(why=ORIGINAL)
        return places.reader(
            config,
            about["piece"]["repo"],
            prefer=prefer,
            provider=about.get("provider") or about.get("by", [""])[0],
            models=models,
            barred=barred,
            avoid=avoid,
            now=now,
            clock=clock or time.time,
            project=about["project"],
            continuing=old is not None,
        )

    return place


def _model(target: Row) -> Row:
    return {
        "instanceId": target["providerInstanceId"],
        "model": target["model"],
        "options": [{"id": key, "value": value} for key, value in target.get("options", {}).items()],
    }


def _matches(target: Row, model: Mapping[str, object], required: str) -> bool:
    return target.get("providerInstanceId") == model.get("instanceId") == required and bool(target.get("model")) and target["model"] == model.get("model")


def silent(world: desk.World, lead: Address, now: float) -> str:
    if lead[0] == world.here or lead == desk.NOBODY:
        return ""
    heard = world.listed.get(lead[0])
    if heard and now - heard < neighbours.SILENT_S:
        return ""
    long = f"for {neighbours.since(now - heard)}" if heard else "yet"
    return f"Nobody here has heard from your lead's machine {long}, so nobody knows whether it was stopped. No reader begins until it is heard."


def _heard(state: Path) -> dict[str, float]:
    with neighbours.opened(state) as db:
        return dict(db.execute("SELECT id, heard FROM machines")) if db else {}


_RUNS: Final = "orchestration_v2_projection_runs"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_SHAPE: Final[dict[str, Mapping[str, str]]] = {
    _RUNS: dict.fromkeys(("run_id", "thread_id", "status", "payload_json"), "TEXT") | {"ordinal": "INTEGER"},
    _MESSAGES: dict.fromkeys(("message_id", "thread_id", "role", "created_at", "payload_json", "run_id"), "TEXT") | {"streaming": "INTEGER"},
    _ITEMS: dict.fromkeys(("thread_id", "run_id", "type", "status", "payload_json"), "TEXT"),
}
_BY: Final = {
    _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
    _MESSAGES + "_thread_created_idx": ("thread_id", "created_at", "message_id"),
    _ITEMS + "_thread_type_idx": ("thread_id", "type", "status"),
}
_TURNS: Final = f"""
    SELECT r.status, json_array(json_extract(r.payload_json, '$.startedAt'), json_extract(r.payload_json, '$.completedAt'), r.run_id),
           CASE WHEN coalesce(json_extract(r.payload_json, '$.usageLimitContinuationOfRunId'),
                              json_extract(r.payload_json, '$.restartContinuationOfRunId')) IS NULL
                THEN instr(coalesce(json_extract(m.payload_json, '$.text'), ''), ?2) BETWEEN 1 AND ?3 END
      FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
      LEFT JOIN {_MESSAGES} m ON m.message_id = json_extract(r.payload_json, '$.userMessageId')
     WHERE r.thread_id = ?1 ORDER BY r.ordinal DESC LIMIT 20
"""
_ANSWER: Final = f"""
    SELECT m.run_id, json_extract(m.payload_json, '$.text') FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
     WHERE m.thread_id = ? AND m.role = 'assistant' ORDER BY m.created_at DESC LIMIT 20
"""


_WHY: Final = f"""
    SELECT i.type, json_extract(i.payload_json, '$.failure.message'),
           i.status = 'failed' AND json_extract(i.payload_json, '$.failure.class') = 'transport_error'
           AND json_extract(i.payload_json, '$.failure.code') IS NULL
           AND json_extract(i.payload_json, '$.failure.refusal') IS NULL AND json_extract(i.payload_json, '$.refusal') IS NULL
      FROM {_ITEMS} i INDEXED BY {_ITEMS}_thread_type_idx
     WHERE i.thread_id = ?1 AND i.type IN ('run_interrupt_request', 'error', 'refusal')
       AND i.run_id = ?2
    UNION ALL
    SELECT 'reply', NULL, m.streaming = 0 AND json_extract(m.payload_json, '$.text') = ''
           AND json_extract(m.payload_json, '$.refusal') IS NULL AND json_extract(m.payload_json, '$.failure') IS NULL
      FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
     WHERE m.thread_id = ?1 AND m.run_id = ?2 AND m.role = 'assistant'
"""


def assigned(state: Path, prior: Row, project: str, target: Row) -> bool:
    thread = prior.get("thread", "")
    source = prior.get("id", "")
    if not thread.startswith(readings.OURS) or not re.fullmatch(r"[a-f0-9]{8}", source) or not project:
        return False
    with migration_view.opened(desk.store(state)) as db:
        row = db.execute("SELECT lead FROM desk_led WHERE thread = ?", (thread,)).fetchone() if db else None
    if not row or list(neighbours.address(row[0])) != prior.get("writer") or threads.about(thread)[0] != project:
        return False
    turns = _turns(thread, readings.mark(source))
    provider = target.get("providerInstanceId", "")
    return bool(turns and turns[0][0] == "completed" and turns[0][2] and _returning([thread], provider).get(thread) == (provider, target.get("model")))


def _portable(target: Row, place: Place | None) -> bool:
    if target == readings.ANY:
        return True
    return {"providerInstanceId", "model"} <= target.keys() <= {"providerInstanceId", "model", "options"} and (
        place is None or readings.matches({"environmentId": place.machine, **target}, place)
    )


def _permitted(permit: Row, machine: str, scope: str) -> bool:
    return type(permit) is dict and permit.get("machine") == machine and permit.get("scope") == scope and bool(permit.get("permit"))


def begins(state: Path, said: Row) -> Row:
    automatic = said.get("successor", {}).get("automatic", False)
    if automatic != (said.get("do") == review_replacement.AUTOMATIC):
        return {"ok": True, "how": "later", "wait": True, "why": review_replacement.WAIT}
    launch = dict(said["new"])
    permit = launch.pop("placement", None)
    scoped = review_objections.scoped(permit)
    new, lead, goes_on_ = (
        move_t3.New(**launch),
        said["lead"],
        bool(said.get("goes_on")),
    )
    if not new.thread.startswith(readings.OURS):
        raise handed.No("reader_no_reader", "That is no thread of a reader.")
    config, now = paths.resolve(), time.time()
    turns = _turns(new.thread, str(said.get("mark", "")))
    if any(turn[2] for turn in turns) if goes_on_ else turns:
        return {"ok": True, "how": "there", "why": ""}
    required = goes_on.required() or said.get("required", "")
    if goes_on_:
        required = required or said["target"].get("providerInstanceId")
        if not required or new.thread == lead[1]:
            return {"ok": True, "how": "later", "wait": True, "why": ORIGINAL}
    if required and not _matches(said["target"], new.model, required):
        return {"ok": True, "how": "later", "wait": True, "why": WAITING}
    continuing = goes_on_ and bool(said.get("prior"))
    if goes_on_ and (said.get("successor") or new.order == new.thread):
        return {"ok": True, "how": "later", "wait": True, "why": ORIGINAL}
    if continuing:
        if new.thread != said["prior"].get("thread") or new.model != _model(said["target"]) or not assigned(state, said["prior"], new.project, said["target"]):
            return {"ok": True, "how": "later", "wait": True, "why": ORIGINAL}
    elif goes_on_ and _returning([new.thread], required).get(new.thread) != (required, new.model.get("model")):
        return {"ok": True, "how": "later", "wait": True, "why": ORIGINAL}
    if "placement" in said["new"]:
        machine = threads.machine()
        scope = review_pending.binding(machine, lead, said["repo"], said["tip"], said["reservation"], said["target"], launch)
        if (
            (not scoped and not _permitted(permit, machine, scope))
            or goes_on_
            or said.get("successor")
            or new.thread != new.order
            or new.model != _model(said["target"])
        ):
            return {"ok": True, "how": "later", "wait": True, "why": readings.UNKNOWN}
    elif not goes_on_ and not said.get("successor") and review_pending.guarded(state, new.order):
        return {"ok": True, "how": "later", "wait": True, "why": readings.UNKNOWN}
    why = places.still(config, said["target"], now, reservation=said["reservation"], continuing=continuing, physical=said.get("physical"))
    if scoped:
        if why or set(permit) != {review_objections.KEY} or not review_objections.claim(state, said, launch, permit[review_objections.KEY]):
            return {"ok": True, "how": "later", "wait": True, "why": why or review_objections.WAIT}
    elif permit and (not why or isinstance(why, places.Headroom)):
        action = review_pending.decide(state, new.order, said["tip"], permit, why, now, AGAIN_S)
        if action == "declined":
            places.release(config, said["reservation"])
            return {"ok": True, "how": "later", "wait": True, "why": why or "the earlier place was released", "declined": permit}
        if action != "start":
            return {"ok": True, "how": "later", "wait": True, "why": why or readings.UNKNOWN}
    if why:
        if required:
            return {"ok": True, "how": "later", "wait": True, "why": threads.one_line(why, 200)}
        return {"ok": True, "how": "refused", "why": threads.one_line(why, 200)}
    if grant := said.get("successor"):
        claim = review_replacement.claim if automatic else review_successor.claim
        why = claim(state, said, grant) if new.model == _model(said["target"]) else review_successor.WAIT
        if why:
            return {"ok": True, "how": "later", "wait": True, "why": why}
    context = packet.along(new.thread) if goes_on_ else ""
    collector = threads.machine() if said.get("collector") else ""
    with desk.writing(state) as db:
        db.execute("INSERT OR IGNORE INTO desk_led(thread, lead, at) VALUES(?, ?, ?)", (new.thread, "\t".join(lead), now))
        if collector:
            older_linked.accept(db, collector, said, now)
    try:
        if goes_on_:
            if retired := said.get("retired"):
                check = review_pending.Delivery(said["tip"], retired, new.thread, readings.mark(said["prior"]["id"]), lead[1])
                if not review_pending.unused(state, [check]):
                    return {"ok": True, "how": "later", "wait": True, "why": review_pending.RETIRING}
            move_t3.says(new.thread, new.order, new.text, new.model, context, required=required, auto_settled=False, review_return=continuing)
            return {"ok": True, "how": "begun", "why": ""}
        first = move_t3.launch(new, required=required) if required else move_t3.launch(new)
    except move_t3.Deferred as wait:
        return {"ok": True, "how": "later", "wait": True, "why": str(wait)}
    except move_t3.Refused as no:
        if scoped:
            return {"ok": True, "how": "later", "wait": True, "why": review_objections.USED}
        places.release(config, said["reservation"])
        return {"ok": True, "how": "refused", "why": threads.one_line(no.args[-1], 200)}
    except (move_t3.Changed, move_t3.Lost, OSError, LookupError) as exc:
        return {"ok": True, "how": "later", "why": threads.one_line(exc, 200)}
    return {"ok": True, "how": "begun" if first else "there", "why": ""}


def _turns(thread: str, mark: str) -> list[tuple[str, str, bool]]:
    first = 1 if thread.startswith(readings.OURS) else sys.maxsize
    with t3_runs.table_reader(_SHAPE, _BY, functions=("json_extract", "json_array", "instr", "coalesce")) as db:
        rows = db.execute(_TURNS, (thread, mark, first)).fetchall()
    found, mine = list[tuple[str, str, bool]](), False
    for status, times, begun in reversed(rows):
        mine = mine if begun is None else bool(begun)
        found.insert(0, (status, times, mine))
    return found


def _returning(names: Collection[str], required: str) -> dict[str, tuple[str, str]]:
    readers = [name for name in names if name.startswith(readings.OURS)]
    current = goes_on.selections(readers, completed=True, review_return=True) if readers else {}
    return {
        key: (row["instanceId"], row["model"])
        for key, row in current.items()
        if row.get("instanceId") and row.get("model") and (not required or row["instanceId"] == required)
    }


def _authorized(state: Path, grant: Row) -> bool:
    here, now = threads.machine(), time.time()
    if not here or here != neighbours.address(grant["writer"])[0]:
        return False
    hands = _hands(state, "tip = ? AND over = 0", grant["tip"])
    if len(hands) != 1:
        return False
    hand = hands[0]
    pending = hand.next
    if not pending or pending.get("successor") != grant or pending.get("goes_on") or pending.get("begun"):
        return False
    current = _Go(paths.resolve(), here, now)
    current.names = kept_messages.places(state)
    current.marks = review_repairs.requests(state, hands)
    current.reads(hands)
    its = current.its
    if current.unwanted(hand) is not None or not current.still(hand) or current.required and current.required != grant["target"]["providerInstanceId"]:
        return False
    before = readings.read_before(its, (here, hand.thread), hand.lead, hand.unit, _piece(hand))
    repair = readings.recheck(its, (here, hand.thread), before, current.repairs[hand.thread, hand.tip])
    if not repair.before or repair.evidence != pending.get("evidence", "") or (active := its.of(hand.tip)) and active.state != readings.VOID:
        return False
    prior = review_replacement.prepare(state, its, hand, repair, grant["closure"], current.there)
    if not prior or review_replacement.freeze(hand, repair.before, pending, grant["closure"], prior, here, repair.withdrawn) != grant:
        return False
    if not pending["new"]["text"].endswith(prior):
        return False
    if repair.withdrawn and current.verified.get((hand.thread, hand.tip)) != repair:
        return False
    with readings.writing(state) as db:
        actual = [_hand(row) for row in db.execute(f"SELECT {_COLUMNS} FROM reading_hands WHERE tip = ? AND over = 0", (hand.tip,))]
        return actual == hands and (grant["machine"] == here or review_replacement.admit(db, grant))


def reserved_review(state: Path, tip: str) -> tuple[_Go, Hand] | None:
    hands = _hands(state, "tip = ?", tip)
    if len(hands) != 1 or not _legacy_first(hand := hands[0]):
        return None
    order = hand.next
    if order["begun"] or order.get("evidence") or order.get("checked") or hand.avoid or hand.causes or order.get("also"):
        return None
    current = _Go(paths.resolve(), threads.machine(), time.time())
    current.names = kept_messages.places(state)
    current.marks = review_repairs.requests(state, hands)
    current.reads(hands)
    its, piece = current.its, _piece(hand)
    writer = current.here, hand.thread
    before = readings.read_before(its, writer, hand.lead, hand.unit, piece)
    repair = readings.recheck(its, writer, before, current.repairs[hand.thread, tip])
    if current.unwanted(hand) is not None or not current.still(hand) or repair != readings.Repair() or hand.about.get("merged"):
        return None
    place = Place(**order["place"])
    name = readings.OURS + order["id"]
    plan = its.plan(hand.lead, hand.unit)
    if (
        not place.machine
        or not place.project
        or not place.reservation
        or not re.fullmatch("[0-9a-f]{8}", order["id"])
        or not hand.at <= order["at"] <= current.now
        or (current.required and not _matches(place.target, order["new"]["model"], current.required))
        or (plan and not _fits_plan(hand, plan, current.required))
        or (hand.about["project"], piece.repo) not in review_evidence.projects_here(state)
    ):
        return None
    remote = place.machine != current.here
    limited = remote and place.machine not in current.names
    called = neighbours.name_here(state) if remote and not limited else ""
    if remote and not limited and not called:
        return None
    if limited:
        piece = piece._replace(folder=Path("."), file="")
    verdicts = [x for x in before if x.state in (GO, FIX)]
    step = readings.Step("", target=place.target, place=place, last=verdicts[-1] if verdicts else None, had=readings.looked(verdicts))
    title = readings.title(order["id"], hand.unit, step, its.world.titles.get(writer, ("", 0))[0])
    version = order.get("form")
    if not isinstance(version, str) or not version or readings.short_order(readings.verdict_form(version), "") is None:
        return None
    text = reading_order.replay(order["id"], hand.unit, piece, step, called, version=version)
    if order["new"] != move_t3.New(name, name, place.project, title, text, _model(place.target), "", False, "")._asdict():
        return None
    return (current, hand) if _hands(state, "tip = ?", tip) == hands else None


def _fits_plan(hand: Hand, plan: readings.Plan, required: str) -> bool:
    if plan.target == readings.ANY:
        return True
    its = hand.next
    place = Place(**its["place"])
    preference = (
        not required
        and plan.target.keys() == {"providerInstanceId", "model"}
        and 0 < plan.when < hand.at <= hand.about.get("said", 0) <= its["at"]
        and place.reservation
        and its["new"]["project"] == place.project
        and its["new"]["model"] == _model(place.target)
    )
    return bool(preference or readings.matches({"environmentId": place.machine, **plan.target}, place))


def low_repair(state: Path, tip: str) -> tuple[Known, Hand, review_repairs.Marks, list[review_repairs.Source]] | None:
    hands = _hands(state, "tip = ? AND over = 0", tip)
    if len(hands) != 1:
        return None
    hand = hands[0]
    if hand.next or hand.began:
        return None
    current = _Go(paths.resolve(), threads.machine(), time.time())
    current.names = kept_messages.places(state)
    current.marks = review_repairs.requests(state, hands)
    links = current.reads(hands)
    its, key = current.its, (hand.thread, tip)
    mine = current.here, hand.thread
    before = readings.read_before(its, mine, hand.lead, hand.unit, _piece(hand))
    repair = readings.recheck(its, mine, before, current.repairs[key])
    if repair.why != readings.CAPTAIN or repair.before or not review_repairs.submitted(its, hand):
        return None
    marks = current.marks[key]
    numbers = sorted({n for names in marks.values() for n in names})
    matched = [links.get((hand.about["piece"]["repo"], n), []) for n in numbers]
    if any(len(group) != 1 for group in matched) or hands != _hands(state, "tip = ? AND over = 0", tip):
        return None
    return its, hand, marks, [group[0] for group in matched]


def stands(state: Path, said: Row) -> Row:
    if review_objections.KEY in said:
        return {"ok": True, "readers": {}, review_objections.KEY: review_objections.answer(state, said[review_objections.KEY])}
    if request := said.get("placement"):
        machine = threads.machine()
        permit = review_pending.offer(state, machine, request["order"], request["scope"]) if machine == request["machine"] else {}
        return {"ok": True, "readers": {}, "placement": permit}
    found: Row = {}
    if pending := said.get("unused"):
        checks = [review_pending.Delivery(*row) for row in pending]
        ready = _returning([check.thread for check in checks], goes_on.required())
        unused = review_pending.unused(state, [check for check in checks if check.thread in ready])
        return {"ok": True, "readers": {}, "machine": threads.machine(), "unused": [list(check) for check in unused]}
    if low := said.get("check_low"):
        from harness_core import review_captain

        return {"ok": True, "readers": {}, "check_low": review_captain.answer(state, low)}
    if authorize := said.get("authorize"):
        return {"ok": True, "readers": {}, "authorized": _authorized(state, authorize)}
    if names := said.get("closures"):
        return {"ok": True, "readers": {}, "closures": review_successor.closures(names)}
    if evidence := said.get("evidence"):
        return {"ok": True, "readers": {}, "evidence": review_evidence.answered(evidence, state)}
    if grant := said.get("successor"):
        return {"ok": True, "readers": {}, "confirmed": review_successor.confirmed(state, grant)}
    if names := said.get("closed"):
        return {"ok": True, "readers": {}, "closed": review_successor.closed(names)}
    for thread, mark in said["readers"]:
        turns = _turns(str(thread), str(mark))
        at = next((n for n, turn in enumerate(turns) if turn[2]), None)
        if at is None:
            continue
        if thread.startswith(readings.OURS):
            first = max(n for n, turn in enumerate(turns) if turn[2])
            at = next((n for n in range(first + 1) if json.loads(turns[n][1])[0]), 0)
        status, times, _ = turns[at]
        began, ended, run = json.loads(times)
        its: Row = {"status": status, "began": readings.seconds(began), "ended": readings.seconds(ended)}
        if thread.startswith(readings.OURS) and status in t3_runs.FINISHED:
            its |= _end(thread, status, its["ended"], run, readings.marked(mark))
        found[thread] = its
    if found:
        for name, receipt in review_replacement.received(state, found).items():
            found[name]["receipt"] = receipt
        if said.get("review_receipts"):
            review_objections.received(state, found)
        older_linked.confirm(state, threads.machine(), said["readers"], found)
    if said.get("returning"):
        allowed = _returning(said["returning"], said.get("required", ""))
        closures: dict[str, str] = {}
        with suppress(*readings.broken()):
            closures = review_successor.closures(set(said["returning"]) - allowed.keys())
        return {"ok": True, "readers": found, "returning": {name: model for name, (_, model) in allowed.items()}, "selections": allowed, "closures": closures}
    return {"ok": True, "readers": found}


def _end(thread: str, status: str, ended: float, run: str, id_: str) -> Row:
    with t3_runs.table_reader(_SHAPE, _BY, functions=("json_extract",)) as db:
        replies: dict[str, str] = {}
        for which, text in db.execute(_ANSWER, (thread,)):
            replies.setdefault(which, text or "")
        evidence = db.execute(_WHY, (thread, run)).fetchall()
        whys = {kind: message for kind, message, _ in evidence}
    confirmed = evidence[0][0] if ended and len(evidence) == 1 and evidence[0][2] else ""
    ran = t3_runs.model_at(thread, ended)
    until = t3_runs.full_until(thread) if status == "failed" else None
    answer = next((text for text in replies.values() if f"VERDICT {id_} " in text.replace("*", "").replace("`", "")), replies.get(run, ""))
    stopped_ = status == "interrupted" and "run_interrupt_request" in whys
    if (stopped_ or status == "cancelled") and time.time() < ended + 60:
        return {"status": "waiting"}
    return {
        "answer": str(whys.get("error") or "") if status == "failed" else answer,
        "empty": status == "completed" and not answer and confirmed == "reply",
        "transport": status == "failed" and until is None and confirmed == "error",
        "ran": [[ran.instance, ran.model]] if ran else [],
        "until": until,
        "stopped": stopped_,
    }


def ends(state: Path, said: Row) -> Row:
    thread, mark = str(said["thread"]), str(said["mark"])
    ours, turns = thread.startswith(readings.OURS), _turns(thread, mark)
    if ours and turns and not turns[0][2] and thread != readings.OURS + readings.marked(mark):
        return {"ok": True}
    waits_ = ours and t3_runs.full_until(thread) is not None
    if turns and turns[0][2] and (turns[0][0] not in t3_runs.FINISHED or waits_):
        move_t3.stop(thread, TAKES_OVER)
    if ours and turns and (turns[0][2] or (turns[0][0] in t3_runs.FINISHED and not waits_)):
        move_t3.t3("thread", "settle", thread, seconds=who_hears.ANSWER_S)
    return {"ok": True}


def waits(state: Path, now: float) -> float:
    with migration_view.opened(readings.store(state)) as db:
        if not db or not db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'reading_hands'").fetchone():
            return float("inf")
        ask = "SELECT min(due) FROM reading_hands WHERE over = 0 OR next <> '' OR ends <> '[]'"
        due = db.execute(ask).fetchone()[0]
    return float("inf") if due is None else float(due)


class Beside:
    def __init__(self, config: paths.HarnessPaths) -> None:
        self.config = config
        self.pool = ThreadPoolExecutor(1)
        self.now: Future[None] | None = None
        self.next = 0.0

    def goes(self) -> None:
        if time.monotonic() < self.next or self.busy():
            return
        self.next = time.monotonic() + LOOK_S
        if waits(self.config.state, time.time()) <= time.time():
            self.now = self.pool.submit(look, self.config)

    def busy(self) -> bool:
        return bool(self.now and not self.now.done())

    def open(self) -> bool:
        return self.busy() or waits(self.config.state, time.time()) < time.time() + 60

    def ends(self) -> None:
        self.pool.shutdown()


def comparison(config: paths.HarnessPaths, hand: Hand, confirm: Callable[[], None], still_current: Callable[[], None]) -> None:
    current = _Go(config, threads.machine(), time.time(), comparison=hand)
    current.names = kept_messages.places(current.state)
    current.marks = review_repairs.requests(current.state, [hand])
    current.reads([hand])
    if not current.ordinary(hand) or current.held(hand) or not current.still(hand):
        return
    if original(config.state, hand.thread, hand.tip) != hand:
        return
    if pending := hand.next:
        machine = pending["place"]["machine"]
        thread = readings.OURS + pending["id"]
        if (
            pending["new"]["thread"] != thread
            or pending["new"]["order"] != thread
            or pending["new"]["model"] != _model(pending["place"]["target"])
            or pending["new"]["project"] != pending["place"]["project"]
            or pending.get("goes_on")
            or pending.get("successor")
            or pending.get("old")
            or pending.get("attempt") != 1
            or pending.get("round") != 1
            or pending.get("code") != FIRST
            or pending.get("also")
            or pending.get("fresh") != neighbours_list.digest([(current.here, hand.thread), hand.lead, hand.unit, hand.tip, hand.about])
            or current.needs(hand)[0] != FIRST
        ):
            return
        current.asks_all([hand])
        stand = current.asked.get((machine, thread), {})
        if stand.get("began") and stand.get("status") in desk.WORKS | desk.ENDED and not stand.get("stopped"):
            confirm()
            still_current()
            if original(config.state, hand.thread, hand.tip) == hand:
                current.admits(hand, stand["began"])
        return
    if current.needs(hand)[0] != FIRST:
        return
    confirm()
    if original(config.state, hand.thread, hand.tip) != hand:
        return
    confirmed = time.monotonic()
    taken = current.takes(hand, FIRST)
    if taken.next and taken.next["attempt"] == taken.next["round"] == 1 and not taken.next["old"]:
        still_current()
        if original(config.state, hand.thread, hand.tip) == taken and time.monotonic() - confirmed < LOOK_S:
            current.begins(taken)


def issued_task(state: Path, hand: Hand, review: Reading) -> str:
    piece = _piece(hand)
    called = ""
    if review.reader[0] != review.writer[0]:
        if review.reader[0] in kept_messages.places(state):
            called = neighbours.name_here(state)
            if not called:
                raise desk.No("return_unknown", readings.UNKNOWN)
        else:
            piece = piece._replace(folder=Path("."), file="")
    if not (version := readings.recorded_version(hand.about["order"], review)):
        raise desk.No("return_unknown", readings.UNKNOWN)
    return reading_order.replay(review.id, hand.unit, piece, readings.Step(""), called, version=version)


def look(config: paths.HarnessPaths, now: float | None = None) -> None:
    state, here = config.state, threads.machine()
    fixed = now is not None
    now = time.time() if now is None else now
    if not here:
        return
    from harness_core import review_older

    with suppress(*readings.broken()):
        current = _Go(config, here, now, choice_clock=(lambda: now) if fixed else None)

        with suppress(*readings.broken()):
            if due := _hands(state, review_older.DUE, now):
                current.names = kept_messages.places(state)
                current.older = review_older.prepare(state, here, now, due, current.there)
        with files.exclusive_lock(readings.store(state).with_name("looks.lock"), timeout_s=0):
            current.all()
    due = waits(state, now)
    if now + 60 <= due < float("inf"):
        neighbours.wakes_at(state, due)


@dataclass
class _Deliveries:
    pending: int = 0
    ready: Hand | None = None


@dataclass
class _Go:
    config: paths.HarnessPaths
    here: str
    now: float
    comparison: Hand | None = None
    its: Known = field(init=False)
    asked: dict[Address, Row] = field(default_factory=dict[Address, Row])
    mute: set[str] = field(default_factory=set[str])
    returning: dict[Address, tuple[str, str]] = field(default_factory=dict[Address, tuple[str, str]])
    repairs: dict[review_repairs.Key, readings.Repair] = field(default_factory=dict[review_repairs.Key, readings.Repair])
    pending: dict[review_repairs.Key, Hand | None] = field(default_factory=dict[review_repairs.Key, Hand | None])
    closures: dict[Address, str] = field(default_factory=dict[Address, str])
    keep: set[str] = field(default_factory=set[str])
    writers: set[str] = field(default_factory=set[str])
    previous_shares: set[str] | None = field(default_factory=set[str])
    sharing: dict[review_repairs.Key, Hand] = field(default_factory=dict[review_repairs.Key, Hand])
    older: dict[review_repairs.Key, OlderProof] = field(default_factory=dict[review_repairs.Key, OlderProof])
    choice_clock: Callable[[], float] | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        self.state = self.config.state
        self.required = goes_on.required()

    def all(self) -> None:
        open_ = "(over = 0 OR next <> '' OR ends <> '[]')"
        due = f"FROM reading_hands WHERE {open_} AND due <= ?"
        hands = _hands(self.state, f"{open_} AND ((thread, unit) IN (SELECT thread, unit {due}) OR tip IN (SELECT tip {due}))", self.now, self.now)
        hands = [hand for hand in hands if review_pending.readable(hand)]
        if not hands:
            return
        self.names = kept_messages.places(self.state)
        self.marks = review_repairs.requests(self.state, hands)
        before = self.shown(hands)
        self.reads(hands)
        self.asks_all(hands)
        if self.settles(hands):
            self.reads(hands)
        self.wakes(hands)
        waiting = self.retirements(hands)
        for hand in hands:
            if (hand.thread, hand.tip) in waiting:
                continue
            try:
                self.one(hand)
            except readings.broken() as exc:
                said = getattr(exc, "said", "") or getattr(exc, "code", "") or type(exc).__name__
                _notes(
                    self.state,
                    hand,
                    due=self.now + 60,
                    why=f"no reader could begin just now ({threads.one_line(said, 120)}), and it is tried again in a minute",
                )
        if self.shown(hands) != before:
            desk.spread(self.state, self.now)

    def shown(self, hands: Collection[Hand]) -> list[Any]:
        tips = (json.dumps([one.tip for one in hands]),)
        with migration_view.opened(readings.store(self.state)) as db:
            if not db:
                return []
            mine = "SELECT thread, tip, why, over > 0 FROM reading_hands WHERE tip IN (SELECT value FROM json_each(?)) ORDER BY thread, tip"
            theirs = "SELECT id, state, began > 0, why FROM readings WHERE tip IN (SELECT value FROM json_each(?)) ORDER BY id"
            return [*db.execute(mine, tips), *db.execute(theirs, tips)]

    def reads(self, hands: Collection[Hand]) -> dict[review_repairs.Key, list[review_repairs.Source]]:
        world = desk.world(self.state, self.here)
        self.pending = review_pending.recover(self.state, world, hands, self.now)
        if self.pending:
            hands = [self.pending.get((h.thread, h.tip)) or h for h in hands]
            self.marks.update(review_repairs.requests(self.state, [h for h in self.pending.values() if h]))
        links, self.keep = review_repairs.sources(self.state, hands, self.marks)
        issuer_projects: dict[str, str] = {}
        with suppress(*readings.broken()):
            links.update(review_evidence.recover(self.state, world, hands, self.marks, links, self.there, issuer_projects=issuer_projects))
        tips = {one.tip for one in hands} | {source.tip for rows in links.values() for source in rows}
        for hand in hands:
            if prior := review_withdrawn.named(hand.about["piece"]):
                tips.add(prior)
            integration = hand.about.get("integration", {})
            if parent := integration.get("parent"):
                tips.add(parent)
                if integration.get("returns"):
                    tips.update(hand.about["piece"]["mends"])
                    tips.update(hand.about["piece"]["older"])
        self.its = readings.known(self.state, world, self.now, tips)
        for hand in hands:
            piece = hand.about["piece"]
            if piece.get("base") and piece.get("repo"):
                self.its.bases[(self.here, hand.thread), hand.tip] = piece["repo"], piece["base"]
        self.its.issuer_projects = issuer_projects
        with suppress(*readings.broken()):
            links.update(review_archive.recover(self.state, self.its, hands, self.marks, links, self.there))
        independent = (
            review_repairs.separate(self.state, self.its) if any(ids for group in self.marks.values() for ids in group.values()) else set[review_repairs.Key]()
        )
        historical: dict[review_repairs.Key, OlderProof] = {}
        if self.older:
            from harness_core import review_older

            with suppress(*readings.broken()):
                historical = review_older.proofs(self.state, self.its, hands, self.marks, links, independent, self.older)
        resolved: dict[review_repairs.Key, readings.Repair] = {}
        for hand in hands:
            key = hand.thread, hand.tip
            proof = historical.get(key)
            separate = proof.independent if proof else independent
            repair = review_successor.resolve(self.its, hand, self.marks.get(key), links, separate)
            if proof and repair == readings.Repair():
                repair = readings.Repair(points=proof.points, evidence=proof.stamp)
            resolved[key] = review_withdrawn.candidate(self.its, hand, repair)
        held = readings.conflicts(self.state, self.its, hands, resolved)
        held.update(key for key, proof in self.pending.items() if not proof)
        self.repairs = {
            **resolved,
            **dict.fromkeys(held, readings.Repair(why=readings.UNKNOWN)),
        }
        return links

    def there(self, machine: str, ask: Row) -> Row:
        place = "" if machine == self.here else self.names.get(machine)
        if place is None:
            return places_linked.read(self.config, machine, ask)
        if place and ask["do"] in ("reader-begins", review_replacement.AUTOMATIC):
            try:
                places_linked.check(machine)
                ask = ask | places_linked.measurements(self.config, machine)
            except (Stays, *neighbours.broken()) as no:
                raise handed.No("reader_no_way", str(no)) from None
        return handed.there(self.config, place, ask)

    def asks_all(self, hands: Collection[Hand]) -> None:
        want: defaultdict[str, dict[str, str]] = defaultdict(dict)
        required = self.required
        returning: defaultdict[str, set[str]] = defaultdict(set)
        receipts = {h.next["place"]["machine"] for h in hands if review_objections.KEY in h.next}
        units = {hand.unit for hand in hands}
        older = {tip for hand in hands for tip in hand.about["piece"]["older"]}
        for one in self.its.readings:
            if one.state == FIX and (one.unit in units or one.tip in older) and one.reader[1].startswith(readings.OURS):
                returning[one.reader[0]].add(one.reader[1])
        for hand in hands:
            if prior := self.repairs[hand.thread, hand.tip].before:
                returning[prior.reader[0]].add(prior.reader[1])
            if hand.next:
                want[hand.next["place"]["machine"]][hand.next["new"]["thread"]] = readings.mark(hand.next["id"])
                if hand.next.get("goes_on"):
                    returning[hand.next["place"]["machine"]].add(hand.next["new"]["thread"])
            for one in (self.its.of(hand.tip), self.own(hand)):
                if one and _still(one) and one.began and one.reader[1]:
                    want[one.reader[0]][one.reader[1]] = readings.mark(one.id)
        for machine in want.keys() | returning.keys():
            try:
                ask: Row = {"do": "reader-stands", "readers": [*want[machine].items()]}
                if machine in receipts:
                    ask["review_receipts"] = True
                if returning[machine]:
                    ask.update(required=required, returning=sorted(returning[machine]))
                said = self.there(machine, ask)
                self.asked |= {(machine, thread): row for thread, row in said["readers"].items()}
                if "closures" not in said:
                    continue
                self.closures.update({(machine, thread): receipt for thread, receipt in said["closures"].items() if receipt})
                for thread, (provider, model) in said.get("selections", {}).items():
                    if provider and (not required or provider == required) and model:
                        self.returning[machine, thread] = provider, model
            except readings.broken():
                self.mute.add(machine)

    def retirements(self, hands: Collection[Hand]) -> set[review_repairs.Key]:
        retiring: dict[review_repairs.Key, Hand] = {}
        resubmitted: dict[review_repairs.Key, Hand] = {}
        for hand in hands:
            key = hand.thread, hand.tip
            if _reserved(hand) and (hand.ends or hand.over or not self.still(hand) or self.word(hand)):
                retiring[key] = hand
            elif not hand.began and hand.about.get("retired") and not hand.next.get("begun"):
                if not hand.next or (hand.next["place"]["machine"], hand.next["new"]["thread"]) not in self.asked:
                    resubmitted[key] = hand
        if not retiring and not resubmitted:
            return set()
        waiting = retiring.keys() | resubmitted.keys()
        with suppress(*readings.broken()):
            unused = self.undelivered([*retiring.values(), *resubmitted.values()])
            waiting -= resubmitted.keys() & unused
            self.retire([*retiring.values(), *(resubmitted[k] for k in waiting - retiring.keys())], retiring.keys() & unused)
        return waiting

    def undelivered(self, hands: Collection[Hand]) -> set[review_repairs.Key]:
        checks: defaultdict[str, list[review_pending.Delivery]] = defaultdict(list)
        keys: dict[review_pending.Delivery, review_repairs.Key] = {}
        for hand in hands:
            with suppress(*readings.broken()):
                if not self.held(hand) and (delivery := _delivery(self.its, hand)):
                    machine, check = delivery
                    if machine not in self.mute and (machine, check.thread) not in self.asked:
                        checks[machine].append(check)
                        keys[check] = hand.thread, hand.tip
        free = review_pending.unclaimed(self.state, keys)
        confirmed: set[review_repairs.Key] = set()
        for machine, group in checks.items():
            wanted = [check for check in group if check.order in free]
            if not wanted:
                continue
            with suppress(*readings.broken()):
                answer = self.there(machine, {"do": "reader-stands", "readers": [], "unused": wanted})
                if answer.get("ok") is True and answer.get("machine") == machine:
                    unused = {review_pending.Delivery(*row) for row in answer["unused"]}
                    confirmed.update(keys[check] for check in wanted if check in unused)
        return confirmed

    def held(self, hand: Hand) -> bool:
        world = self.its.world
        mine = self.here, hand.thread
        return (
            self.unwanted(hand) is not None
            or who_hears.leads(world, mine) != hand.lead
            or any(
                world.now(x) != x or x in world.done or x in world.queue_held or x in world.moving or world.states.get(x) in threads.BY_HAND
                for x in (mine, hand.lead)
            )
            or any(x.kind == desk.DONT and world.open(x) and (x.unit == hand.unit or mine in (x.sender, x.lead)) for x in world.asks)
        )

    def retire(self, hands: Collection[Hand], confirmed: set[review_repairs.Key]) -> None:
        rows: list[list[Any]] = []
        releases: set[str] = set()
        for hand in hands:
            retired = None
            if (hand.thread, hand.tip) in confirmed and not hand.about.get("retired"):
                route = _its(hand.next) if hand.next else hand.ends[0]
                retired = [route, _scope(self.its, hand)]
                if hand.next:
                    releases.add(hand.next["place"]["reservation"])
            over = self.now if retired else hand.over
            if not over and _reserved(hand) and not self.still(hand):
                over = self.now
            rows.append([hand.thread, hand.tip, hand.about["said"], hand.next or None, hand.ends, retired, over])
        if not rows:
            return
        places.release(self.config, releases)
        query = """UPDATE reading_hands AS h SET
                     about=CASE WHEN value ->> 5 IS NULL THEN about ELSE json_set(about,'$.retired',value -> 5) END,
                     next=CASE WHEN value ->> 5 IS NULL THEN next ELSE '' END,
                     ends=CASE WHEN value ->> 5 IS NULL THEN ends ELSE '[]' END,
                     why=CASE WHEN value ->> 5 IS NULL THEN ?2 ELSE ?3 END, over=value ->> 6, due=?4
                   FROM json_each(?1)
                   WHERE h.thread=value ->> 0 AND h.tip=value ->> 1 AND NOT h.began AND h.about ->> '$.said'=value ->> 2
                     AND json(nullif(h.next,'')) IS value ->> 3 AND json(h.ends)=value -> 4"""
        with readings.writing(self.state) as db:
            db.execute(query, (json.dumps(rows), review_pending.RETIRING, review_pending.RETIRED, self.now + AGAIN_S))

    def settles(self, hands: Collection[Hand]) -> bool:
        ended: list[tuple[Any, ...]] = []
        failed: dict[str, tuple[str, str, str, str]] = {}
        sources: list[review_repairs.Source] = []
        reports: dict[str, Row] = {}
        copies = Counter(one.id for one in self.its.readings)
        titles: dict[str, Verdict] = {}
        for hand in hands:
            one = self.own(hand)
            if not one or not _still(one) or not one.reader[1].startswith(readings.OURS):
                continue
            stand = self.asked.get(one.reader)
            if one.replacement and (one.replacement == "invalid" or not stand or stand.get("receipt") != one.receipt):
                continue
            if stand and (said := _judged(stand, one)) and said.why != (one.why if one.state == VOID else None):
                if one.why == readings.GIVEN_UP and said.state == VOID:
                    continue
                ran = [x for x in stand["ran"] if x]
                model = "/".join(ran[-1]) if ran else one.model
                titles[one.id] = said
                if said.state in (GO, FIX):
                    sources.extend(review_repairs.findings(one, self.its.world.projects.get(one.reader, ""), stand["answer"]))
                    if report := older_linked.accepted(hand, one, stand, self.its.world, said.state if copies[one.id] == 1 else ""):
                        reports[one.id] = report
                if said.state == VOID and said.why in readings.TRANSIENT:
                    failed[one.id] = hand.thread, hand.tip, one.reader[0], one.target["providerInstanceId"]
                ended.append((one.id, said.state, model, said.found, said.why, said.until))
        if not ended:
            return False
        with readings.writing(self.state) as db:
            ask = f"""UPDATE readings SET told = CASE WHEN state = 'void' THEN 0 ELSE told END,
                           state = value ->> 1, ended = ?, model = value ->> 2, found = value -> 3, why = value ->> 4, until = value ->> 5
                        FROM json_each(?) WHERE readings.id = value ->> 0 AND {readings.STILL} RETURNING id"""
            changed = {row[0] for row in db.execute(ask, (self.now, json.dumps(ended)))}
            held = _hold_failed_hosts(db, [failed[id_] for id_ in changed if id_ in failed], self.now)
            review_repairs.remember(db, sources, self.now)
            older_linked.stage(db, reports, changed, self.now)
        if not changed:
            return False
        for hand in hands:
            if (hand.thread, hand.tip) in held:
                hand.avoid[:] = held[hand.thread, hand.tip]
        readings.show(self.state, titles, self.now)
        for thread in {hand.thread for hand in hands}:
            readings.look(self.state, (self.here, thread), self.now, spreads=False)
        return True

    def wakes(self, hands: Collection[Hand]) -> None:
        with migration_view.opened(readings.store(self.state)) as db:
            ask = "SELECT id FROM readings WHERE told = 1 AND state IN ('go', 'fix') AND tip IN (SELECT value FROM json_each(?))"
            open_ = {row[0] for row in db.execute(ask, (json.dumps([one.tip for one in hands]),))} if db else set[str]()
        required = self.required
        given = {(hand.thread, hand.tip): hand for hand in hands}
        if required:
            pending = {hand.thread for hand in hands if (last := self.its.of(hand.tip)) and last.state in (GO, FIX)}
            if pending:
                current = goes_on.selections(pending, auto_settled=True, completed=True)
                self.writers = {key for key, row in current.items() if row.get("instanceId") == required}
        heard_: list[str] = []
        for one in [one for one in self.its.readings if one.id in open_ and one.reader[1].startswith(readings.OURS)]:
            to, text = self.its.world.now(one.writer), readings.heard(self.its, one)
            if required and (to != one.writer or self.its.stopped(self.its.world.now(one.lead), one.unit)):
                continue
            if to[0] != self.here:
                heard_.append(one.id)
                continue
            again = one.state == FIX and one.round < readings.ROUNDS
            hand = given.get((to[1], one.tip)) if again else None
            anew = partial(packet.along, to[1], hand.about.get("said", hand.at), hand.about["piece"].get("file", "")) if hand else None
            if self.tells(to, one, text, anew):
                heard_.append(one.id)
        if heard_:
            with readings.writing(self.state) as db:
                ask = "UPDATE readings SET told = 2 WHERE id IN (SELECT value FROM json_each(?))"
                db.execute(ask, (json.dumps(heard_),))

        self.sharing = {(h.thread, h.tip): h for h in hands if not h.over and h.about.get("sharing")}
        try:
            self.previous_shares = self.shared_before([h for h in hands if not h.about.get("sharing")])
        except OSError, sqlite3.Error, HarnessError:
            self.previous_shares = None

    @cached_property
    def deliveries(self) -> tuple[_Go, dict[review_repairs.Key, _Deliveries]]:
        current = _Go(self.config, self.here, self.now)
        current.its = readings.known(self.state, desk.world(self.state, self.here), self.now, {tip for _, tip in self.sharing})
        if current.required != self.required:
            return current, {}
        current.writers = self.writers
        groups = current.waiting_shares(self.sharing)
        current.previous_shares = current.shared_before([group.ready for group in groups.values() if group.ready])
        return current, groups

    def waiting_shares(self, pending: dict[review_repairs.Key, Hand]) -> dict[review_repairs.Key, _Deliveries]:
        world = self.its.world
        recipients = {key: world.now((self.here, key[0])) for key in pending}
        originals = {(line.sender, line.unit): line for line in world.lines if (line.sender[1], line.tip) in pending}
        table = "orchestration_v2_projection_threads"
        names = {who for machine, who in recipients.values() if machine == self.here}
        with t3_runs.table_reader({table: {"thread_id": "TEXT", "project_id": "TEXT"}}, {}, functions=()) as db:
            projects = dict(
                db.execute(f"SELECT thread_id, project_id FROM {table} WHERE thread_id IN (SELECT value FROM json_each(?))", (json.dumps([*names]),))
            )
        ask = """SELECT s.thread, s.tip, s.unit, s.lead, s.at FROM json_each(?) k CROSS JOIN reading_shares s
                 ON s.thread=k.value ->> 0 AND s.tip=k.value ->> 1 AND s.source=k.value ->> 2
                 WHERE s.at>=? ORDER BY s.at, s.unit"""
        with migration_view.opened(readings.store(self.state)) as db:
            if not db:
                return {}
            rows = db.execute(ask, (json.dumps([[*key, h.about["sharing"]] for key, h in pending.items()]), self.now - desk.KEPT_S)).fetchall()
        result = {key: _Deliveries() for key in pending}
        for thread, tip, unit, lead, at in rows:
            key = thread, tip
            hand, to, group = pending[key], recipients[key], result[key]
            line = world.newest.get((to, unit))
            if line and line.sender != (self.here, thread):
                line = originals.get(((self.here, thread), unit))
            if line and (line.said > at or line.said == at and (not self.ready(line, tip) or world.dropped(line))):
                continue
            group.pending += 1
            if group.ready or not line or line.said != at:
                continue
            if to[0] != self.here or projects.get(to[1]) != hand.about["project"] or desk.repo_of(world, line) != hand.about["piece"]["repo"]:
                continue
            owner = who_hears.brought(world, line.sender, neighbours.address(lead), at, unit=unit, tip=tip)
            item = hand._replace(unit=unit, lead=owner, about={**hand.about, "said": at})
            if not self.held(item._replace(thread=to[1])):
                group.ready = item
        return result

    def share_key(self, hand: Hand, one: Reading) -> str:
        submitted = float(hand.about.get("said", hand.at))
        receiving = json.dumps([one.writer[0], self.here, hand.thread, hand.unit, hand.tip])
        return f"shared-reading:{one.id}:{desk.key(receiving, str(submitted))}"

    def shared_before(self, hands: Collection[Hand]) -> set[str]:
        notices: dict[str, tuple[Hand, Reading, str, bool]] = {}
        for hand in hands:
            one = self.its.of(hand.tip)
            if hand.over or not one or one.state not in (GO, FIX) or one is self.own(hand):
                continue
            key = self.share_key(hand, one)
            for wake in (key, f"reading:{one.id}"):
                message = f"harness:notice:{desk.key(hand.thread, 'wake:' + wake)}:message"
                notices[message] = hand, one, key, wake != key
        if not notices:
            return set()
        ask = f"""SELECT m.message_id, m.thread_id, m.created_at, json_extract(m.payload_json, '$.text')
                  FROM json_each(?) k CROSS JOIN {_MESSAGES} m ON m.message_id = k.value
                  WHERE m.role = 'user' AND json_valid(m.payload_json)"""
        with t3_runs.table_reader({_MESSAGES: _SHAPE[_MESSAGES]}, {}, functions=("json_extract", "json_valid")) as db:
            rows = db.execute(ask, (json.dumps([*notices]),)).fetchall()
        heard: set[str] = set()
        legacy: list[tuple[str, str, float, str]] = []
        for message, thread, at, text in rows:
            hand, one, key, unscoped = notices[message]
            submitted = float(hand.about.get("said", hand.at))
            if thread != hand.thread or readings.seconds(at) < submitted:
                continue
            if not isinstance(text, str) or not text.startswith(f"{who_hears.OURS}\n{hand.unit}: {readings.told(one)} "):
                continue
            if unscoped:
                legacy.append((thread, f"woke:reading:{one.id}", submitted, key))
            else:
                heard.add(key)
        if legacy:
            confirmed = """SELECT k.value ->> 3 FROM json_each(?) k CROSS JOIN desk_told d
                           ON d.thread = k.value ->> 0 AND d.what = k.value ->> 1 AND d.at >= k.value ->> 2"""
            with migration_view.opened(desk.store(self.state)) as db:
                if db:
                    heard.update(key for (key,) in db.execute(confirmed, (json.dumps(legacy),)))
        return heard

    def tells(self, whom: Address, one: Reading, text: str, anew: Callable[[], str] | None = None, *, hand: Hand | None = None) -> bool:
        if self.required and whom[1] not in self.writers:
            return False
        key = f"reading:{one.id}"
        if hand:
            if self.previous_shares is None:
                return False
            key = self.share_key(hand, one)
            if key in self.previous_shares and threads.follow(self.its.world.moves, (self.here, hand.thread)) == whom:
                return True
            if not hand.about.get("project") and whom == (self.here, hand.thread):
                return False
        self.its.world.alive[whom] = time.time()
        return bool(who_hears.wake(self.state, self.its.world, whom, {key: text}, self.now, returning=True, anew=anew))

    def own(self, hand: Hand) -> Reading | None:
        return self.its.of(hand.tip, (self.here, hand.thread))

    def covered(self, hand: Hand) -> bool:
        about = hand.about
        later = sorted(r.id for tip in about["piece"]["older"] if (r := self.its.of(tip)) and r.state == GO and r.ended >= about.get("said", hand.at))
        if not later or later == about.get("checked") or not (piece := _piece(hand)).folder.is_dir():
            return False
        if not landing.to_read(self.state, self.its, piece)[0]:
            return True
        _notes(self.state, hand, about={**about, "checked": later})
        return False

    def deliver(self, hand: Hand, one: Reading | None) -> None:
        current, groups = self.deliveries
        group = groups.get((hand.thread, hand.tip))
        if group is None or current.its.of(hand.tip) != one:
            self.rests(hand, readings.UNKNOWN, self.now + AGAIN_S, receiving=True)
            return
        if not group.pending:
            self.over(hand, None, receiving=True)
            return
        if not one or hand.about["sharing"] != _source(self.here, hand.about["project"], one):
            _notes(self.state, hand, receiving=True, why=readings.UNKNOWN, due=self.now + AGAIN_S)
            return
        item = group.ready
        if not item or one.state not in (GO, FIX) or not current.shares(item, one):
            self.rests(hand, "", self.now + 30, receiving=True)
            return
        with readings.writing(self.state) as db:
            if not db.execute(
                "DELETE FROM reading_shares WHERE thread=? AND tip=? AND unit=? AND at=? AND source=?",
                (item.thread, item.tip, item.unit, item.about["said"], item.about["sharing"]),
            ).rowcount:
                return
        if group.pending > 1:
            self.rests(hand, "", self.now + SHORT_S, receiving=True)
        else:
            self.over(hand, None, receiving=True)

    def one(self, hand: Hand) -> None:
        if hand.about.get("sharing") and not hand.over:
            try:
                self.deliver(hand, self.its.of(hand.tip))
            except readings.broken():
                self.rests(hand, readings.UNKNOWN, self.now + AGAIN_S, receiving=True)
            return
        lead = who_hears.brought(
            self.its.world,
            (self.here, hand.thread),
            hand.lead,
            hand.at,
            unit=hand.unit,
            tip=hand.tip,
        )
        hand = hand._replace(lead=lead)
        hand = self.tells_ends(self.for_a_unit(hand))
        one, own = self.its.of(hand.tip), self.own(hand)
        if own and own.state == OPEN and own.began and own.reader[1].startswith(readings.OURS):
            if word := self.ends_it(hand):
                self.halts(hand, own, word)
                return
            code, _, due = self.at_work(own)
            if not code:
                self.rests(hand, "", due)
                return
            if one is not own or not self.still(hand):
                self.halts(hand, own, readings.NEEDLESS)
                return
        if own and own.why == readings.GIVEN_UP and not own.ended and one and one is not own and one.began:
            hand = self.gives_up(hand, own)
        theirs = one if one is not own and not hand.over and self.still(hand) else None
        if theirs and theirs.state in (GO, FIX):
            if self.shares(hand, theirs):
                self.over(hand, own, receiving=True)
            else:
                self.rests(hand, "", self.now + 30, receiving=True)
            return
        if (one and one.state in (GO, FIX)) or hand.over or not self.still(hand) or not one and self.covered(hand):
            self.over(hand, own)
            return
        if hand.next and (why := self.unwanted(hand)) is not None:
            if why:
                self.rests(hand, why, self.now + 30)
                return
            hand = self.drops(hand)
        for _ in range(AT_ONCE):
            if hand.next:
                hand, again = self.begins(hand)
                if not again:
                    return
            code, why, due = self.needs(hand)
            if not code:
                self.rests(hand, why, due)
                return
            taken = self.takes(hand, code)
            if not taken.next or (hand.thread, hand.tip) in self.older:
                return
            hand = taken
        _notes(self.state, hand, due=self.now + SHORT_S)

    def shares(self, hand: Hand, one: Reading) -> bool:
        to = self.its.world.now((self.here, hand.thread))
        said = readings.shared(self.its, one, to)
        required = self.required
        if required and (to != (self.here, hand.thread) or self.its.stopped(self.its.world.now(hand.lead), hand.unit)):
            return False
        if not said or to[0] != self.here or self.now - one.began > 86_400 and not required:
            return True
        return self.tells(to, one, f"{hand.unit}: {said}", hand=hand)

    def drops(self, hand: Hand) -> Hand:
        self.lets_go(hand)
        return self.tells_ends(_notes(self.state, hand, next={}, ends=[*hand.ends, _its(hand.next)]))

    def word(self, hand: Hand, lead: Address | None = None, unit: str = "") -> str:
        lead = self.its.world.now(lead or hand.lead)
        unit = unit or hand.unit
        if self.its.stopped(lead, unit):
            return readings.STOPPED
        plan = self.its.review_plan(lead, unit, hand)
        return readings.NEEDLESS if plan and (plan.joined or not plan.target) else ""

    def ends_it(self, hand: Hand) -> str:
        word = self.word(hand)
        others = (x for x in self.its.world.lines if x.sender != (self.here, hand.thread) and self.ready(x, hand.tip))
        return "" if word == readings.NEEDLESS and any(not self.word(hand, x.lead, x.unit) for x in others) else word

    def for_a_unit(self, hand: Hand) -> Hand:
        mine = (x for x in self.its.world.lines if x.sender == (self.here, hand.thread))
        lie = [line.unit for line in mine if self.ready(line, hand.tip)]
        wants = [unit for unit in lie if not self.word(hand, hand.lead, unit)]
        among = wants or lie or [hand.unit]
        return hand if hand.unit in among else _notes(self.state, hand, unit=among[0])

    def unwanted(self, hand: Hand) -> str | None:
        lead = self.its.world.now(hand.lead)
        if self.word(hand):
            return ""
        approved = self.comparison
        scoped = approved and (hand.thread, hand.tip, hand.at, hand.about, hand.unit, lead) == (
            approved.thread,
            approved.tip,
            approved.at,
            approved.about,
            approved.unit,
            approved.lead,
        )
        if self.its.world.trouble or not scoped and silent(self.its.world, lead, self.now):
            return "no reader begins, because nobody knows right now whether it was stopped"
        return None

    def still(self, hand: Hand) -> bool:
        its = (x for x in self.its.world.lines if x.sender == (self.here, hand.thread) and x.unit == hand.unit)
        return any(self.ready(line, hand.tip) for line in its)

    def ready(self, line: desk.Line, tip: str) -> bool:
        return bool(line.ready and line.tip == tip and self.its.world.mark(line.key).over < line.at)

    def over(self, hand: Hand, own: Reading | None, *, receiving: bool = False) -> None:
        gone = [*hand.ends]
        if hand.next:
            self.lets_go(hand)
            gone.append(_its(hand.next))
        if own and own.reader[1].startswith(readings.OURS):
            if own.state in (GO, FIX) and not self.told(own):
                _notes(self.state, hand, receiving=receiving, next={}, ends=gone, due=self.now + 30, why="")
                return
            its = [*own.reader, readings.mark(own.id)]
            gone += [] if its in gone else [its]
        one = self.its.of(hand.tip)
        began = one.began if one and one.state != VOID else hand.began
        hand = _notes(self.state, hand, receiving=receiving, over=hand.over or self.now, began=began, next={}, ends=gone, why="")
        if not receiving or hand.over:
            self.tells_ends(hand)

    def halts(self, hand: Hand, one: Reading, why: str) -> None:
        with readings.writing(self.state) as db:
            ask = "UPDATE readings SET state = 'void', why = ?, ended = ?, told = 0 WHERE id = ? AND state = 'open'"
            db.execute(ask, (why, self.now, one.id))
        gone = [*hand.ends, [*one.reader, readings.mark(one.id)]]
        self.tells_ends(_notes(self.state, hand, ends=gone, due=self.now + BEGINS_S))

    def gives_up(self, hand: Hand, one: Reading) -> Hand:
        with readings.writing(self.state) as db:
            ask = "UPDATE readings SET state = 'void', why = ?, ended = ?, told = 2 WHERE id = ?"
            db.execute(ask, (readings.GIVEN_UP, self.now, one.id))
        return self.tells_ends(_notes(self.state, hand, ends=[*hand.ends, [*one.reader, readings.mark(one.id)]]))

    def told(self, one: Reading) -> bool:
        with migration_view.opened(readings.store(self.state)) as db:
            row = db.execute("SELECT told FROM readings WHERE id = ?", (one.id,)).fetchone() if db else None
        return not row or row[0] == 2 or self.now - one.began > 86_400 and not self.required

    def tells_ends(self, hand: Hand) -> Hand:
        left: list[list[str]] = []
        own = self.own(hand) if hand.ends else None
        repair = own and (own.state == GO and own.id in self.keep or own.state == FIX and own.round < readings.ROUNDS and not self.word(hand))
        for machine, thread, mark in hand.ends:
            if repair and own and own.reader == (machine, thread) and mark == readings.mark(own.id):
                continue
            try:
                self.there(machine, {"do": "reader-ends", "thread": thread, "mark": mark})
            except (*readings.broken(), move_t3.Changed, move_t3.Refused, move_t3.Lost):
                if self.now - hand.at < 86_400:
                    left.append([machine, thread, mark])
        if left == hand.ends:
            return _notes(self.state, hand, due=self.now + AGAIN_S) if left else hand
        return _notes(self.state, hand, ends=left)

    def needs(self, hand: Hand) -> tuple[str, str, float]:
        its, now = self.its, self.now
        lead, one = its.world.now(hand.lead), its.of(hand.tip)
        if (why := self.unwanted(hand)) is not None:
            needless = self.word(hand) == readings.NEEDLESS
            return "", why, self.late(hand) if needless else self.soon(hand)
        if one and one.state == OPEN:
            late = one.when + BEGINS_S
            if not one.began:
                return (UNSENT, "", 0) if now >= late else ("", "", late)
            return self.at_work(one)
        said = float(hand.about.get("said", hand.at))
        own = self.own(hand)
        if own and not (own.why == readings.STOPPED and own.ended < said):
            return self.ended(own, hand)
        if not its.review_plan(lead, hand.unit, hand):
            if UNNAMED in hand.causes or not (grace := hand.about["piece"].get("by_hand_s")):
                return "", hand.why, self.late(hand)
            if now < (by := hand.at + grace):
                return "", "", by
            if by_hand := self.by_hand(hand):
                return "", by_hand, now + AGAIN_S
        why, ends_ = readings.still_at(its, (self.here, hand.thread), lead, hand.unit, _piece(hand), said)
        return ("", why, now + 30 if ends_ else self.soon(hand)) if why else (FIRST, "", 0)

    def soon(self, hand: Hand) -> float:
        return self.now + (30 if self.now - hand.at < STUCK_S else BEGINS_S)

    def late(self, hand: Hand) -> float:
        return self.now + (AGAIN_S if self.now - hand.at < 86_400 else STUCK_S)

    def at_work(self, one: Reading) -> tuple[str, str, float]:
        now, late = self.now, one.began + BEGINS_S
        if stand := self.asked.get(one.reader):
            if stand["began"] or stand["status"] in t3_runs.FINISHED:
                return "", "", now + (30 if one.reader[1].startswith(readings.OURS) else BEGINS_S)
            return (NEVER, "", 0) if now >= late else ("", "", late)
        if not one.reader[1]:
            return (NEVER, "", 0) if now >= late else ("", "", late)
        if one.reader[0] in self.mute and now - _heard(self.state).get(one.reader[0], 0) > GONE_S:
            return GONE, "", 0
        return "", "", now + BEGINS_S

    def ended(self, one: Reading, hand: Hand) -> tuple[str, str, float]:
        lead = self.its.world.now(hand.lead)
        if one.why == readings.STOPPED and one.unit == hand.unit and self.its.renewed(lead, hand.unit) < one.when:
            return "", "its reader was stopped by somebody, so nobody begins by itself", self.now + BEGINS_S
        if one.why == readings.FULL:
            stand = self.asked.get(one.reader)
            if stand and stand["began"] and stand["status"] not in t3_runs.FINISHED:
                return "", "", self.now + 30
            return FAILED, "", 0
        if one.why in (readings.STOPPED, readings.NEEDLESS):
            return FIRST, "", 0
        if one.why == readings.GIVEN_UP:
            return HUNG, "", 0
        return FAILED if one.why.startswith(readings.BROKE) else SILENT, "", 0

    @cached_property
    def manual(self) -> tuple[dict[str, list[who_read.Word]], list[set[str]], set[str]]:
        world = self.its.world
        known = {world.now(one.reader): one.unit for one in sorted(self.its.readings, key=lambda r: r.when)}
        active = {who: title for who, (title, _) in world.titles.items() if world.states.get(who) in desk.WORKS and goes_on.reads(title)}
        if self.comparison and (pending := self.comparison.next):
            active.pop((pending["place"]["machine"], readings.OURS + pending["id"]), None)
        titles = [_names(known.get(who, title)) for who, title in active.items()]
        named = {desk.heading(title).casefold() for who, title in active.items() if who not in known}
        return _by_tip(self.state, self.now), titles, named

    def by_hand(self, hand: Hand) -> str:
        words, titles, named = self.manual
        if word := next((w for w in reversed(words.get(hand.tip[:7], [])) if w.at >= hand.at and _names_it(w, hand.tip)), None):
            _notes(self.state, hand, over=self.now, began=word.at, why="")
            return "it was read by somebody whom its lead has asked"
        if (about := _names(hand.unit)) and any(about <= title for title in titles):
            if (ticket := threads.TICKET.search(hand.unit)) and (hand.unit == ticket[0] or hand.unit.casefold() not in named):
                return "waiting while a reader is active on the same ticket"
            return "somebody whom its lead has asked reads it"
        return ""

    def ordinary(self, hand: Hand, place: Place | None = None) -> bool:
        plan = self.its.review_plan(self.its.world.now(hand.lead), hand.unit, hand)
        return (
            not hand.began
            and not hand.over
            and not hand.ends
            and not hand.avoid
            and not hand.about.get("retired")
            and not hand.about.get("integration")
            and not self.its.of(hand.tip)
            and self.repairs[hand.thread, hand.tip] == readings.Repair()
            and (not plan or not plan.joined and _portable(plan.target, place))
        )

    def takes(self, hand: Hand, code: str, *, replacing: bool = False) -> Hand:
        original = hand
        key = hand.thread, hand.tip
        if key in self.pending:
            checked_hand = self.pending[key]
            if not checked_hand or code != FIRST or hand.next or not review_pending.matches(hand, checked_hand):
                return _notes(self.state, hand, why=readings.UNKNOWN, due=self.now + AGAIN_S)
            hand = checked_hand
        if (last := self.own(hand)) and last.replacement:
            return _notes(self.state, hand, why=review_successor.USED, due=self.now + AGAIN_S)
        if _hands(self.state, "tip = ? AND thread <> ? AND next <> ''", hand.tip, hand.thread):
            return _notes(self.state, hand, due=self.now + 30)
        causes = [
            *hand.causes,
            *([code] if code in CAUSES and code not in hand.causes else []),
        ]
        piece = _piece(hand)
        mine = self.here, hand.thread
        prior = readings.read_before(self.its, mine, hand.lead, hand.unit, piece)
        repair = readings.recheck(self.its, mine, prior, self.repairs[hand.thread, hand.tip])
        grant = repair.successor
        closure = self.closures.get(repair.before.reader, "") if repair.before and not grant else ""
        history = checked = ""
        if closure or repair.earlier and repair.earlier.refused:
            checked = review_replacement.prepare(self.state, self.its, hand, repair, closure, self.there)
            if not checked:
                return _notes(self.state, hand, why=review_replacement.WAIT, due=self.now + AGAIN_S)
            if closure:
                history = checked
        old = self.its.of(hand.tip)
        required = self.required
        choose = asks(self.config, self.its, hand, self.now, full_desk=bool(history), clock=self.choice_clock)
        select = choose
        if replacing:
            previous = hand.next["place"]
            avoiding = hand._replace(avoid=[*hand.avoid, [previous["machine"], "", self.now + AGAIN_S, self.now]])
            elsewhere = asks(self.config, self.its, avoiding, self.now, clock=self.choice_clock)

            def another(prefer: Row, barred: set[str], prior: Reading | None) -> Place:
                if prior or prefer and not _portable(prefer, Place(**previous)):
                    return Place(why=ORIGINAL)
                found = elsewhere(previous["target"], barred, None)
                if found.machine and found.target == previous["target"]:
                    return found
                if found.reservation:
                    places.release(self.config, found.reservation)
                return choose(previous["target"], barred, None)

            select = another

        step = readings.chosen(
            self.its,
            (self.here, hand.thread),
            hand.lead,
            hand.unit,
            piece,
            select,
            repair=repair,
            returning=self.returning,
            replace_closed=bool(history),
        )
        place = step.place
        first = (
            code == FIRST
            and not step.before
            and not step.last
            and not step.drops
            and not step.gives_up
            and step.round == step.attempt == 1
            and not grant
            and not checked
            and not history
            and hand is original
            and self.ordinary(hand, place)
        )
        ordinary = first and (required or replacing or self.comparison is not None)
        if replacing and (not ordinary or not place or not place.machine or step.why or place.target != hand.next["place"]["target"]):
            if place and place.reservation:
                places.release(self.config, place.reservation)
            return self.postpones(hand, step.why or WAITING)[0]
        if (hand is not original or hand.about.get("retired")) and place and place.machine and not review_pending.requested(self.its, hand, step):
            places.release(self.config, place.reservation)
            return _notes(self.state, original, why=readings.UNKNOWN, due=self.now + AGAIN_S)
        if place and place.machine and (step.why or required and place.target.get("providerInstanceId") != required):
            places.release(self.config, place.reservation)
            return _notes(self.state, hand, why=step.why or WAITING, due=self.now + AGAIN_S)
        if not place or not place.machine:
            mine = self.here, hand.thread
            if (
                place
                and self.now - hand.at >= STUCK_S
                and not any(x.sender == mine and x.unit == hand.unit and x.text == desk.NO_READER and x.when >= hand.at for x in self.its.world.asks)
            ):
                desk.say(
                    self.state,
                    mine,
                    self.its.world.now(hand.lead),
                    hand.unit,
                    self.now,
                    directed=False,
                    asks={desk.STUCK: (desk.NO_READER, "the harness keeps looking")},
                )
                desk.spread(self.state, self.now)
            return _notes(self.state, hand, why=step.why, due=self.now + AGAIN_S, causes=causes)
        limited = place.machine != self.here and place.machine not in self.names
        if (grant or history) and limited:
            places.release(self.config, place.reservation)
            return _notes(self.state, hand, why=review_replacement.WAIT if history else review_successor.WAIT, due=self.now + AGAIN_S)
        called = neighbours.name_here(self.state) if place.machine != self.here and not limited else ""
        if place.machine != self.here and not called and not limited:
            places.release(self.config, place.reservation)
            return _notes(self.state, hand, why="the reader cannot reach this machine", due=self.now + AGAIN_S, causes=causes)
        id_ = hand.next["id"] if replacing else grant["id"] if grant else token_hex(4)
        order = f"{readings.OURS}{id_}"
        number = step.before.reader[1] if step.before else order
        version = readings.SCOPED_REPRODUCE if piece.repo in reading_order.HERE_FIRST else readings.SCOPED_ORDINARY
        if not piece.folder.is_dir():
            from harness_core import older

            piece = piece._replace(folder=older.repositories(self.state).get(piece.repo, piece.folder))
        separate = self.its.separate()
        also = tuple(x for x in hand.about.get("merged", ()) if x not in separate)
        if also:
            piece = piece._replace(around=(("Read these merged commits in full", also), *piece.around))
        if limited:
            piece = piece._replace(folder=Path("."), file="")
        text = reading_order.replay(id_, hand.unit, piece, step._replace(last=None) if grant or history else step, called, version=version)
        if points := self.repairs[hand.thread, hand.tip].points:
            text = readings.remind(text, id_, points)
        if history:
            text += "\n\n## Previous review\n" + history
        writer = self.its.world.titles.get((self.here, hand.thread), ("", 0))[0]
        title = readings.title(id_, hand.unit, step, writer)
        new = move_t3.New(order, number, place.project, title, text, _model(place.target), "", False, "")
        about: Row = {
            "also": list(also),
            "form": version,
            **{"id": id_, "at": self.now, "begun": 0, "code": code, "old": old.id if old else ""},
            **{"round": step.round, "attempt": step.attempt, "place": asdict(place), "new": new._asdict(), "goes_on": bool(step.before)},
        }
        direct = first and not replacing and bool(called and hand.about.get("project") and place.project)
        form = readings.verdict_form(version)
        if (limited or direct) and form == readings.REPRODUCE_FORM:
            about["collector"] = older_linked.CollectionOrder(
                id_, neighbours_list.join(mine), neighbours_list.join((place.machine, number)), place.project, piece.repo, piece.base, hand.tip, form
            ).fields(text if direct else "")
        if repair.evidence:
            about["evidence"] = repair.evidence
        if checked and not history:
            about["checked"] = neighbours_list.digest(checked)
        if history and repair.before:
            grant = review_replacement.freeze(hand, repair.before, about, closure, history, self.here, repair.withdrawn)
        if grant:
            about["successor"] = grant
        if ordinary:
            about["fresh"] = neighbours_list.digest([mine, hand.lead, hand.unit, hand.tip, hand.about])
            about["new"]["placement"] = {}
        if replacing:
            about.update(at=hand.next["at"], retry=self.now)
            saved = None
            try:
                saved = self.save_place(hand, about, "", self.now + SHORT_S)
                return saved or hand
            finally:
                if not saved:
                    places.release(self.config, place.reservation)
        with readings.writing(self.state) as db:
            if hand is not original:
                about[review_pending.RETURN] = True
                free = review_pending.reserve(db, original, hand, about, self.now + SHORT_S)
            else:
                free = db.execute(
                    """UPDATE reading_hands SET next = ?1, due = ?2, causes = ?3 WHERE thread = ?4 AND tip = ?5 AND next = '' AND over = 0
                       AND NOT EXISTS (SELECT 1 FROM readings WHERE tip = ?5 AND state <> 'void' AND id <> ?6)""",
                    (json.dumps(about), self.now + SHORT_S, json.dumps(causes), hand.thread, hand.tip, about["old"]),
                ).rowcount
            if free and hand is original:
                ask = "UPDATE readings SET state = 'void', why = ?, told = 2 WHERE state = 'open' AND id IN (SELECT value FROM json_each(?))"
                db.execute(ask, (readings.GIVEN_UP, json.dumps(step.gives_up)))
                ask = "DELETE FROM readings WHERE began = 0 AND id <> ? AND id IN (SELECT value FROM json_each(?))"
                db.execute(ask, (about["old"], json.dumps(step.drops)))
        if not free:
            places.release(self.config, place.reservation)
            return original._replace(next={})
        return hand._replace(next=about, causes=causes, due=self.now + SHORT_S)

    def rests(self, hand: Hand, why: str, due: float, *, receiving: bool = False) -> None:
        one = self.its.of(hand.tip)
        began = {"began": one.began if one.state != VOID else 0.0} if one else {}
        _notes(self.state, hand, receiving=receiving, why=why, due=due, **began)

    def lets_go(self, hand: Hand) -> None:
        with suppress(*readings.broken()):
            places.release(self.config, hand.next["place"]["reservation"])

    def save_place(self, hand: Hand, pending: Row, why: str, due: float) -> Hand | None:
        query = """UPDATE reading_hands SET next=?,why=?,due=?
                   WHERE thread=? AND tip=? AND CASE WHEN json_valid(next) THEN json(next) END=json(?)
                     AND unit=? AND lead=? AND CASE WHEN json_valid(about) THEN json(about) END=json(?)
                     AND NOT over AND NOT began AND ends='[]' AND CASE WHEN json_valid(avoid) THEN json(avoid) END=json(?)
                     AND NOT EXISTS (SELECT 1 FROM readings WHERE tip=reading_hands.tip AND state<>'void')
                     AND NOT EXISTS (SELECT 1 FROM reading_starts WHERE tip=reading_hands.tip)
                     AND NOT EXISTS (SELECT 1 FROM reading_successors WHERE tip=reading_hands.tip)"""
        with readings.writing(self.state) as db:
            args = (json.dumps(pending), why, due, hand.thread, hand.tip, json.dumps(hand.next), hand.unit, "\t".join(hand.lead), json.dumps(hand.about))
            if not db.execute(query, (*args, json.dumps(hand.avoid if _legacy_first(hand) else []))).rowcount:
                return None
        return hand._replace(next=pending, why=why, due=due)

    def postpones(self, hand: Hand, why: str) -> tuple[Hand, bool]:
        if review_objections.KEY in hand.next:
            due = self.now + (SHORT_S if why == review_objections.USED else AGAIN_S)
            with readings.writing(self.state) as db:
                saved = db.execute(
                    """UPDATE reading_hands SET why=?,due=?
                       WHERE thread=? AND tip=? AND NOT over AND NOT began AND json(next)=json(?) AND json(about)=json(?)""",
                    (why, due, hand.thread, hand.tip, json.dumps(hand.next), json.dumps(hand.about)),
                )
            return hand._replace(why=why, due=due) if saved.rowcount else hand, False
        if hand.next.get("fresh") or _legacy_first(hand):
            pending = {**hand.next, "waiting": True}
            return self.save_place(hand, pending, why, self.now + AGAIN_S) or hand, False
        if hand.next.get("waiting") and hand.why == why:
            return _notes(self.state, hand, due=self.now + AGAIN_S), False
        return _notes(self.state, hand, next={**hand.next, "waiting": True}, why=why, due=self.now + AGAIN_S), False

    def reselect(self, hand: Hand, required: str, model: str, prior: Reading) -> tuple[Hand, bool]:
        its = hand.next
        machine = its["place"]["machine"]
        prefer = {"environmentId": machine, "providerInstanceId": required, "model": model}
        self.lets_go(hand)
        place = asks(self.config, self.its, hand, self.now, clock=self.choice_clock)(prefer, set(), prior)
        if (place.machine, place.target.get("providerInstanceId"), place.target.get("model")) != (machine, required, model):
            if place.reservation:
                places.release(self.config, place.reservation)
            return self.postpones(hand, ORIGINAL)
        new = {**its["new"], "model": _model(place.target)}
        pending = {**its, "new": new, "place": asdict(place), "at": self.now}
        return _notes(self.state, hand, next=pending, why="", due=self.now + SHORT_S), False

    def successor(self, hand: Hand, ask: Row, grant: Row) -> bool:
        machine = hand.next["place"]["machine"]
        if machine != self.here and not kept_messages.places(self.state).get(machine):
            return False
        prior = self.its.of(grant["source"])
        if not prior or not self.there(machine, {"do": "reader-stands", "readers": [], "successor": grant}).get("confirmed"):
            return False
        by, thread = prior.reader
        closed = self.there(by, {"do": "reader-stands", "readers": [], "closed": {thread: prior.id}}).get("closed", {})
        answer = review_successor.evidence(prior, closed.get(thread, ""))
        if not answer:
            return False
        now = time.time()
        current = _Go(self.config, self.here, now)
        current.marks = review_repairs.requests(self.state, [hand])
        current.reads([hand])
        repair = current.repairs[hand.thread, hand.tip]
        if repair.successor != grant or repair.before != prior:
            return False
        if not (brief := review_successor.brief(_piece(hand).folder, prior, grant, answer)):
            return False
        if _hands(self.state, "tip = ? AND over = 0", hand.tip) != [hand]:
            return False
        new = ask["new"]
        ask.update(successor=grant, new={**new, "text": readings.introduce(new["text"], grant["id"], brief)})
        return True

    @cached_property
    def verified(self) -> dict[review_repairs.Key, readings.Repair]:
        tips = [tip for (_, tip), repair in self.repairs.items() if repair.evidence]
        hands = _hands(self.state, "over = 0 AND tip IN (SELECT value FROM json_each(?))", json.dumps(tips))
        current = _Go(self.config, self.here, time.time(), older=self.older)
        current.names = kept_messages.places(self.state)
        hands = [hand for hand in hands if review_pending.readable(hand)]
        current.marks = review_repairs.requests(self.state, hands)
        current.reads(hands)
        return {(hand.thread, hand.tip): current.repairs[hand.thread, hand.tip] for hand in hands if current.still(hand) and current.unwanted(hand) is None}

    def prepare_place(self, hand: Hand) -> tuple[Hand, bool]:
        its = hand.next
        mine = self.here, hand.thread
        machine, target = its["place"]["machine"], its["place"]["target"]
        thread = its["new"]["thread"]
        if (
            its["fresh"] != neighbours_list.digest([mine, hand.lead, hand.unit, hand.tip, hand.about])
            or not self.ordinary(hand, Place(**its["place"]))
            or self.held(hand)
            or not self.still(hand)
            or its.get("successor")
            or its.get("goes_on")
            or its.get("old")
            or its.get("attempt") != 1
            or its.get("code") != FIRST
            or its["new"].get("order") != thread
            or thread != readings.OURS + its["id"]
            or its["new"]["model"] != _model(target)
            or "placement" not in its["new"]
        ):
            return self.postpones(hand, readings.UNKNOWN)
        plain = dict(its["new"])
        permit = plain.pop("placement")
        scope = review_pending.binding(machine, mine, hand.about["piece"]["repo"], hand.tip, its["place"]["reservation"], target, plain)
        if permit != {} and not _permitted(permit, machine, scope):
            return self.postpones(hand, readings.UNKNOWN)
        if its.get("declined"):
            if not permit or its["declined"] != permit:
                return self.postpones(hand, readings.UNKNOWN)
            places.release(self.config, its["place"]["reservation"])
            return self.takes(hand, FIRST, replacing=True), False
        if not permit:
            request = {"order": thread, "scope": scope, "machine": machine}
            try:
                proof = self.there(machine, {"do": "reader-stands", "readers": [], "placement": request})
            except readings.broken():
                return self.postpones(hand, readings.UNKNOWN)
            if proof.get("ok") is not True or proof.get("readers") != {}:
                return self.postpones(hand, readings.UNKNOWN)
            if "placement" in proof:
                permit = proof["placement"]
                if not _permitted(permit, machine, scope):
                    return self.postpones(hand, readings.UNKNOWN)
                its = {**its, "new": {**its["new"], "placement": permit}}
            else:
                if its.get("waiting"):
                    return self.postpones(hand, readings.UNKNOWN)
                its = {**its, "fresh": False, "pinned": True, "new": plain}
            if not (saved := self.save_place(hand, its, "", self.now + SHORT_S)):
                return hand, False
            return saved, True
        if not its.get("waiting") and _hands(self.state, "thread=? AND tip=?", hand.thread, hand.tip) != [hand]:
            return hand, False
        return hand, True

    def begins(self, hand: Hand) -> tuple[Hand, bool]:
        its: Row = hand.next
        assigned: Reading | None = None
        machine, thread = its["place"]["machine"], its["new"]["thread"]
        stand = self.asked.get((machine, thread))
        required = self.required
        grant = its.get("successor")
        automatic = grant and grant.get("automatic")
        legacy = _legacy_first(hand)
        approval: Row = {}
        if legacy and _hands(self.state, "thread=? AND tip=?", hand.thread, hand.tip) != [hand]:
            return hand, False
        scoped = review_objections.KEY in its
        if scoped and not legacy:
            return self.postpones(hand, review_objections.WAIT)
        if legacy and not stand:
            if (self.unwanted(hand) is not None if scoped else self.held(hand)) or not self.still(hand):
                return self.postpones(hand, ORIGINAL)
            lead = self.its.world.now(hand.lead)
            plan = self.its.plan(lead, hand.unit) if scoped else self.its.review_plan(lead, hand.unit, hand)
            if plan and not _fits_plan(hand, plan, required):
                return self.postpones(hand, ORIGINAL)
        if not its["begun"] and not stand:
            recovered = its.get(review_pending.RETURN)
            if recovered:
                prepared = self.pending.get((hand.thread, hand.tip))
                if not prepared or prepared.next or not its.get("evidence"):
                    return self.postpones(hand, readings.UNKNOWN)
            target, model = its["place"]["target"], its["new"]["model"]
            mine = self.here, hand.thread
            prior = readings.read_before(self.its, mine, hand.lead, hand.unit, _piece(hand))
            repair = readings.recheck(self.its, mine, prior, self.repairs[hand.thread, hand.tip])
            if repair.why:
                return self.postpones(hand, repair.why)
            recheck = repair.evidence and (not automatic or recovered)
            changed = repair.evidence != its.get("evidence", "") or recheck and self.verified.get((hand.thread, hand.tip)) != repair
            if recovered and _hands(self.state, "tip = ? AND over = 0", hand.tip) != [hand]:
                return hand, False
            if changed:
                return self.postpones(hand, readings.UNKNOWN)
            if repair.withdrawn and not automatic:
                return self.postpones(hand, review_replacement.WAIT)
            if grant and automatic:
                if not repair.before or repair.before.id != grant["fix"] or self.closures.get(repair.before.reader) != grant["closure"] or repair.successor:
                    return self.postpones(hand, review_replacement.WAIT)
            elif grant or repair.successor:
                if not grant or repair.successor != grant or its.get("goes_on") or not readings.matches(grant["target"], Place(**its["place"])):
                    return self.postpones(hand, review_successor.WAIT)
            elif its.get("goes_on"):
                current = self.returning.get((machine, thread))
                if not current and (machine, thread) in self.closures and repair.before and repair.before.reader == (machine, thread):
                    self.lets_go(hand)
                    return _notes(self.state, hand, next={}, due=self.now), True
                if not current or not repair.before or repair.before.reader != (machine, thread) or repair.before.repo != hand.about["piece"]["repo"]:
                    return self.postpones(hand, ORIGINAL)
                if repair.earlier and repair.earlier.refused:
                    checked = review_replacement.prepare(self.state, self.its, hand, repair, "", self.there)
                    if not checked or neighbours_list.digest(checked) != its.get("checked"):
                        return self.postpones(hand, review_replacement.WAIT)
                assigned = repair.before
                provider, name = current
                if target.get("model") != name or not _matches(target, model, provider):
                    return self.reselect(hand, provider, name, assigned)
            elif repair.before or its["round"] > 1:
                return self.postpones(hand, ORIGINAL)
            if required and not _matches(target, model, required):
                return self.postpones(hand, WAITING)
            if its.get("fresh"):
                hand, ready = self.prepare_place(hand)
                if not ready:
                    return hand, False
                its = hand.next
            if scoped:
                try:
                    approval = review_objections.prepare(self.state, hand)
                except readings.broken():
                    approval = {}
                if not approval:
                    return self.postpones(hand, review_objections.WAIT)
            if its.get("waiting") or scoped:
                if _untracked_first(its):
                    its = {**its, "pinned": True}
                arm = "at" if grant or its.get("goes_on") else "retry"
                its = {**its, "waiting": False, arm: self.now}
                if its.get("fresh") or legacy:
                    if not (saved := self.save_place(hand, its, "", self.now + SHORT_S)):
                        return hand, False
                    hand = saved
                else:
                    hand = _notes(self.state, hand, next=its, why="")
        deadline = its.get("retry", its["at"]) + BEGINS_S
        late = self.now >= deadline
        due = min(deadline, self.now + SHORT_S)
        if not its["begun"] and not late and not stand:
            required = goes_on.required()
            if required and (required != self.required or not _matches(its["place"]["target"], its["new"]["model"], required)):
                return self.postpones(hand, WAITING)
            ask: Row = {
                "do": "reader-begins",
                "repo": hand.about["piece"]["repo"],
                "tip": hand.tip,
                "required": required or (its["new"]["model"]["instanceId"] if its.get("goes_on") or its.get("fresh") or its.get("pinned") else ""),
                "new": its["new"],
                "target": its["place"]["target"],
                "reservation": its["place"]["reservation"],
                "lead": [self.here, hand.thread],
                "goes_on": its.get("goes_on", False),
                "mark": readings.mark(its["id"]),
            }
            if scoped:
                if not approval or _hands(self.state, "tip = ?", hand.tip) != [hand]:
                    return self.postpones(hand, review_objections.WAIT)
                ask["new"] = {**its["new"], "placement": approval}
            if its.get("collector"):
                ask["collector"] = its["collector"]
            if assigned:
                ask["prior"] = {"thread": thread, "id": assigned.id, "writer": list(assigned.writer)}
            if retired := hand.about.get("retired"):
                if not assigned or retired[0][:2] != [machine, thread]:
                    return self.postpones(hand, readings.UNKNOWN)
                ask["retired"] = readings.marked(retired[0][2])
            try:
                if automatic:
                    ask.update(do=review_replacement.AUTOMATIC, successor=grant)
                elif grant and not self.successor(hand, ask, grant):
                    return self.postpones(hand, review_successor.WAIT)
                said = self.there(machine, ask)
            except handed.Unknown:
                said = {"how": "later"}
            except HarnessError:
                said = {"how": "away"}
            if (
                its.get("fresh")
                and said.get("ok") is True
                and said.get("wait") is True
                and said.get("how") == "later"
                and (declined := said.get("declined"))
                and declined == its["new"].get("placement")
            ):
                pending = {**its, "waiting": True, "declined": declined}
                saved = self.save_place(hand, pending, said["why"], self.now + AGAIN_S)
                if saved:
                    self.lets_go(saved)
                return saved or hand, False
            if scoped:
                if said.get("ok") is not True or said.get("how") not in ("begun", "there") or said.get("wait"):
                    return self.postpones(hand, said.get("why") or review_objections.WAIT)
                return self.postpones(hand, review_objections.USED)
            if legacy and (said.get("ok") is not True or said.get("how") not in ("begun", "there", "refused") or said.get("wait")):
                return self.postpones(hand, said.get("why") or UNCONFIRMED)
            if (its.get("fresh") or its.get("pinned")) and (said.get("how") not in ("begun", "there") or said.get("ok") is not True):
                return self.postpones(hand, said.get("why") or readings.UNKNOWN)
            if said.get("wait") or (grant or its.get("goes_on")) and said["how"] in ("refused", "away", "later"):
                return self.postpones(hand, said.get("why") or ORIGINAL)
            if said["how"] == "refused":
                if legacy and _hands(self.state, "thread=? AND tip=?", hand.thread, hand.tip) != [hand]:
                    return hand, False
                self.lets_go(hand)
                return self.wrong(hand), True
            if said["how"] == "away":
                self.lets_go(hand)
                return self.wrong(hand, whole=True), True
            if said["how"] == "later":
                return _notes(self.state, hand, due=due), False
            its = cast(Row, {**its, "begun": self.now})
            if its.get("fresh") or legacy:
                if not (saved := self.save_place(hand, its, "", due)):
                    return hand, False
                hand = saved
            else:
                hand = _notes(self.state, hand, next=its, due=due)
            with suppress(*readings.broken()):
                stands_ = self.there(machine, {"do": "reader-stands", "readers": [[thread, readings.mark(its["id"])]]})
                self.asked |= {(machine, name): row for name, row in stands_["readers"].items()}
                if its.get("goes_on") and said["how"] == "there" and not stands_["readers"]:
                    return self.postpones(hand, ORIGINAL)
        stand = self.asked.get((machine, thread))
        if scoped and stand:
            scope = its[review_objections.KEY]["scope"]
            binding = review_pending.binding(
                machine, (self.here, hand.thread), hand.about["piece"]["repo"], hand.tip, its["place"]["reservation"], its["place"]["target"], its["new"]
            )
            if (
                stand.get(review_objections.KEY) != neighbours_list.digest(scope)
                or binding != scope["binding"]
                or stand["status"] in ("failed", "interrupted", "rolled_back")
            ):
                return self.postpones(hand, review_objections.USED)
        if (
            automatic
            and stand
            and (stand.get("receipt") != neighbours_list.digest(grant) or stand["status"] in ("failed", "cancelled", "interrupted", "rolled_back"))
        ):
            return self.postpones(hand, review_successor.USED)
        if stand and stand["status"] in ("failed", "cancelled", "interrupted", "rolled_back"):
            if stand.get("stopped") or stand["status"] == "cancelled":
                self.over(hand, None)
                return hand, False
            return self.wrong(hand, tells=True, failure=stand), True
        if stand and stand["began"]:
            if not self.admits(hand, stand["began"]) and not scoped:
                self.drops(hand)
            return hand, False
        if late:
            if legacy:
                return self.postpones(hand, UNCONFIRMED)
            if grant or its.get("goes_on") or its.get("fresh") or its.get("pinned"):
                return self.postpones(hand, ORIGINAL)
            return self.wrong(hand, tells=True), True
        return _notes(self.state, hand, due=due), False

    def wrong(
        self,
        hand: Hand,
        *,
        whole: bool = False,
        tells: bool = False,
        failure: Row | None = None,
    ) -> Hand:
        its = hand.next
        machine, who = (
            its["place"]["machine"],
            its["place"]["target"]["providerInstanceId"],
        )
        until = failure.get("until") if failure else self.now + AGAIN_S
        transient = failure and failure.get("transport")
        key = ("" if until is None and not transient else machine, "" if whole else who)
        avoid = {(m, p): [m, p, end, at] for m, p, end, at in hand.avoid if not m or not end or end > self.now}
        avoid[key] = [*key, None if transient else until or 0, self.now]
        ends_ = [*hand.ends, *([_its(its)] if tells else [])]
        return self.tells_ends(_notes(self.state, hand, next={}, avoid=list(avoid.values()), ends=ends_))

    def admits(self, hand: Hand, began: float) -> bool:
        its = hand.next
        one = self.its.of(hand.tip)
        if one and one.state != VOID and one.id not in (its["old"], its["id"]):
            return False
        target, machine = its["place"]["target"], its["place"]["machine"]
        name, _ = self.its.world.told.get(machine, ("", 0.0))
        where = "" if machine == self.here else f" on {threads.one_line(name, 40) or 'another machine'}"
        model = f"{target['providerInstanceId']}/{target['model']}"
        because = f"because {CAUSES[its['code']]}" if its["code"] in CAUSES else ""
        about, ends_ = hand.about, [*hand.ends]
        order: Row = {its["id"]: its.get("also", [])}
        if "form" in its:
            order["form"] = {its["id"]: its["form"]}
        if its.get("collector"):
            order["collector"] = {its["id"]: its["collector"]}
        with readings.writing(self.state) as db:
            ask = "SELECT id, state, reader, began FROM readings WHERE tip = ? AND state <> 'void'"
            was: tuple[str, str, str, float] | None = db.execute(ask, (hand.tip,)).fetchone()
            if was and was[0] == its["id"]:
                return True
            if was and (was[1] != OPEN or was[0] != its["old"]):
                return False
            ask = "SELECT 1 FROM reading_hands WHERE thread = ? AND tip = ? AND over = 0"
            if not db.execute(ask, (hand.thread, hand.tip)).fetchone():
                return False
            grant = its.get("successor")
            if grant or review_objections.KEY in its:
                stored = db.execute(f"SELECT {_COLUMNS} FROM reading_hands WHERE thread = ? AND tip = ?", (hand.thread, hand.tip)).fetchone()
                if not stored or _hand(stored) != hand:
                    return False
            if grant:
                if grant.get("automatic"):
                    if not review_replacement.admit(db, grant):
                        return False
                elif review_successor.original(self.its, hand, grant) is None:
                    return False
            ask = """SELECT id, reader FROM readings WHERE (tip = ? OR (unit = ? AND why = ? AND ended > ?)) AND thread = ? AND state = 'void'
                      AND instr(reader, ?) > 0 AND reader <> ?"""
            its_own = f"{machine}\t{its['new']['thread']}"
            for id_, reader in db.execute(ask, (hand.tip, hand.unit, readings.FULL, self.now - 86_400, hand.thread, f"\t{readings.OURS}", its_own)):
                ends_.append([*neighbours.address(reader), readings.mark(id_)])
            if was:
                said = f"{readings.TAKEN}, {target['model']}{where} since {readings.clock(began)}, {because}"
                db.execute("UPDATE readings SET state = 'void', why = ?, ended = ?, told = 0 WHERE id = ?", (said, self.now, was[0]))
                if was[3] and was[2]:
                    ends_.append([*neighbours.address(was[2]), readings.mark(was[0])])
            db.execute(
                """INSERT INTO readings(id, thread, unit, lead, repo, base, tip, round, attempt, target, own, at, state, began, reader, model, why)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)""",
                (
                    *(its["id"], hand.thread, hand.unit, "\t".join(hand.lead)),
                    *(about["piece"]["repo"], about["piece"]["base"], hand.tip, its["round"], its["attempt"]),
                    *(json.dumps(target), review_replacement.marker(its.get("successor"), hand), its["at"], began or self.now),
                    *(f"{machine}\t{its['new']['thread']}", model, because),
                ),
            )
            review_replacement.expire(db, self.now - KEPT_S)
            db.execute("DELETE FROM reading_findings WHERE at < ?", (self.now - KEPT_S,))
            db.execute(
                """UPDATE reading_hands SET next = '', ends = ?, began = ?, why = '', due = ?,
                   about = json_set(about, '$.order', json(?)) WHERE thread = ? AND tip = ?""",
                (
                    json.dumps(ends_),
                    began,
                    self.now + SHORT_S,
                    json.dumps(order),
                    hand.thread,
                    hand.tip,
                ),
            )
        return True


def _its(next_: Row) -> list[str]:
    return [
        next_["place"]["machine"],
        next_["new"]["thread"],
        readings.mark(next_["id"]),
    ]


def _reserved(hand: Hand) -> bool:
    return bool(not hand.began and hand.about.get("integration", {}).get("returns") and (hand.ends or hand.next.get("goes_on")))


def _scope(its: Known, hand: Hand) -> str:
    plan = its.plan(hand.lead, hand.unit)
    piece = hand.about["piece"]
    return neighbours_list.digest(
        [
            hand.thread,
            hand.tip,
            hand.lead,
            hand.unit,
            hand.about["project"],
            hand.about["ticket"],
            hand.about["integration"],
            [piece[key] for key in ("folder", "repo", "tip", "base", "older", "mends")],
            plan and (plan.lead, plan.unit, plan.target, plan.joined, plan.at),
        ]
    )


def reservation(config: paths.HarnessPaths, mine: Address, tip: str, now: float) -> Row:
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tip):
        raise desk.No("reading_tip", "Give the full commit handed in from this thread.")
    hands = _hands(config.state, "thread=? AND tip=?", mine[1], tip)
    if not hands:
        raise desk.No("reading_missing", "No hand-in for this commit in this thread.")
    hand = hands[0]
    world = desk.world(config.state, mine[0])
    line = world.newest.get((mine, hand.unit))
    if not line or line.tip != tip or world.now(mine) != mine or line.lead != hand.lead or who_hears.leads(world, mine) != hand.lead:
        raise desk.No("reading_changed", "The current hand-in or assignment differs. Ask your captain before retrying.")
    go = _Go(config, mine[0], now)
    go.its = readings.known(config.state, world, now, [tip, *(hand.about["piece"].get("mends") or ())])
    order = hand.next.get("id", "")
    machine, thread = _its(hand.next)[:2] if hand.next else ("", "")
    if hand.ends and not order:
        machine, thread, mark = hand.ends[0]
        order = readings.marked(mark)
    if hand.about.get("retired") and not order:
        machine, thread, mark = hand.about["retired"][0]
        order = readings.marked(mark)
    if one := go.its.of(tip):
        order, (machine, thread) = one.id, one.reader
    if one or hand.began or hand.next.get("begun"):
        status = "started"
    elif review_objections.KEY in hand.next:
        status = "review-only"
    elif go.held(hand):
        status = "held"
    elif hand.ends or hand.over and hand.next or not line.ready and hand.next:
        status = "retiring"
    elif hand.over and hand.about.get("retired") or hand.why.startswith(review_repairs.UNVERIFIED) and _reserved(hand):
        go.names = kept_messages.places(config.state)
        status = "unknown"
        if go.undelivered(hands) and _hands(config.state, "thread=? AND tip=?", mine[1], tip) == hands:
            status = "retired" if hand.over else "blocked"
    elif hand.over:
        status = "ended"
    else:
        status = "reserved" if hand.next else "waiting"
    return dict(ok=True, state=status, tip=tip, unit=hand.unit, order=order, machine=machine, reader=thread, why=hand.why)


def _delivery(its: Known, hand: Hand) -> tuple[str, review_pending.Delivery] | None:
    if hand.next.get("begun") or hand.next.get("successor") or its.of(hand.tip) or its.successors.get(hand.tip):
        return None
    if retired := hand.about.get("retired"):
        if retired[1] != _scope(its, hand):
            return None
        machine, thread, mark = retired[0]
    else:
        ((machine, thread, mark),) = [*hand.ends, *([_its(hand.next)] if hand.next else [])]
    order = readings.marked(mark)
    tip, previous, stamp = hand.about["integration"]["returns"][-1]
    prior = its.of(tip)
    checked = its.reviewed.get((hand.thread, tip))
    if (
        not order
        or mark != readings.mark(order)
        or hand.next
        and not retired
        and hand.next["new"]["order"] != readings.OURS + order
        or not prior
        or prior.state != FIX
        or not checked
        or not stamp
        or checked.refusal != stamp
        or (prior.id, prior.reader, prior.writer, prior.lead, prior.unit) != (previous, (machine, thread), (its.world.here, hand.thread), hand.lead, hand.unit)
        or its.world.now(prior.reader) != prior.reader
    ):
        return None
    return machine, review_pending.Delivery(hand.tip, order, thread, readings.mark(previous), hand.thread)


def _names_it(word: who_read.Word, tip: str) -> bool:
    ends_ = (id_.rpartition("..")[2] for id_ in word.ids)
    return any(len(end) >= 7 and (tip.startswith(end) or end.startswith(tip)) for end in ends_)


def _names(text: str) -> set[str]:
    if tickets := set(re.findall(r"\b[A-Z][A-Z0-9]+-\d+\b", text)):
        return tickets
    return {one for one in re.findall(r"[\w-]{4,}", text.lower())}


def _still(one: Reading) -> bool:
    return one.state == OPEN or (one.state == VOID and (one.why == readings.FULL or (one.why == readings.GIVEN_UP and not one.ended)))


def _judged(stand: Row, one: Reading) -> Verdict | None:
    if stand["status"] not in t3_runs.FINISHED:
        return None
    if stand["until"] is not None:
        return Verdict(VOID, [], readings.FULL, stand["until"])
    if stand["stopped"]:
        return Verdict(VOID, [], readings.STOPPED)
    if stand.get("transport"):
        return Verdict(VOID, [], readings.DISCONNECTED)
    if stand.get("empty"):
        return Verdict(VOID, [], readings.EMPTY_REPLY)
    by, model = one.model.partition("/")[::2]
    child = readings.Child(one.id, stand["status"], "", one.reader, by, model, "", stand["began"], stand["answer"])
    return readings.judged(child, one.tip, "", one.form, one.base)


class Wait(NamedTuple):
    unit: str
    tip: str
    at: float
    began: float
    over: float
    causes: list[str]
    why: str


def _by_tip(state: Path, now: float) -> dict[str, list[who_read.Word]]:
    words, _ = who_read.known(state, now)
    by_tip: defaultdict[str, list[who_read.Word]] = defaultdict(list)
    for word in words:
        for id_ in word.ids:
            by_tip[id_.rpartition("..")[2][:7]].append(word)
    return by_tip


def all_waits(state: Path, since: float) -> list[Wait]:
    found: dict[str, Wait] = {}
    by_tip = _by_tip(state, time.time())
    marks = desk.world(state, threads.machine()).marks
    with migration_view.opened(desk.store(state)) as db:
        ask = "SELECT thread, unit, tip, at, lead(at, 1, 0) OVER (PARTITION BY thread, unit ORDER BY at) FROM desk_handed WHERE at > ? AND tip <> ''"
        known_ = db and db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'desk_handed'").fetchone()
        rows = db.execute(ask, (since,)).fetchall() if db and known_ else []
    for thread, unit, tip, at, newer in rows:
        read = next((w.at for w in by_tip.get(tip[:7], ()) if w.at >= at and _names_it(w, tip)), 0.0)
        mark = marks.get(desk.key(thread, unit))
        over = newer or (mark.first if mark and mark.over >= at else 0.0)
        found[tip[:SHORT]] = Wait(unit, tip, at, read, over, [], "")
    with migration_view.opened(readings.store(state)) as db:
        ask = """SELECT unit, tip, min(at), coalesce(min(CASE WHEN state <> 'void' AND began > 0 THEN began END), 0)
                   FROM readings WHERE at > ? GROUP BY thread, tip"""
        rows = db.execute(ask, (since,)).fetchall() if db else []
    for unit, tip, at, began in rows:
        last = found.get(tip[:SHORT], Wait(unit, tip, at, 0, 0, [], ""))
        found[tip[:SHORT]] = last._replace(at=min(at, last.at), began=began or last.began)
    for one in _hands(state, "at > ?", since):
        last = found.get(one.tip[:SHORT])
        began = one.began or (last.began if last else 0.0)
        found[one.tip[:SHORT]] = Wait(one.unit, one.tip, one.at, began, one.over, one.causes, one.why)
    return sorted(found.values(), key=lambda one: one.at)


def tells(state: Path, said: Row) -> Row:
    return {"ok": True, "waits": [[*one] for one in all_waits(state, float(said["since"]))]}


def counted(waits_: Collection[Wait], now: float) -> Row:
    took = sorted(one.began - one.at for one in waits_ if one.began)
    unread = [one for one in waits_ if not one.began and not one.over]

    def share(part: float) -> float:
        return round(took[min(len(took) - 1, int(part * len(took)))] / 60, 1) if took else 0.0

    return {
        **{"hand_ins": len(waits_), "read": len(took), "half_min": share(0.5), "nine_of_ten_min": share(0.9)},
        **{"over_an_hour": sum(one > 3600 for one in took) + sum(now - one.at > 3600 for one in unread)},
        **{"unread": len(unread), "put_away": sum(bool(one.over and not one.began) for one in waits_)},
        **{"causes": dict(Counter(code for one in waits_ for code in one.causes).most_common())},
    }
