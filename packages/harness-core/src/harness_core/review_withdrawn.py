from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Callable, Collection
from pathlib import Path

from harness_core import board, desk, live, migration_view, neighbours, older_git, own_changes, reading_order, readings, review_evidence
from harness_core.neighbours import Row
from harness_core.neighbours_list import digest, join
from harness_core.readings import GO, Hand, Known, Reading, Repair

_REFERENCE = re.compile(r"\bwithdrawn\s+([a-f0-9]{7,64})\b", re.I)


def named(piece: Row) -> str:
    text = piece.get("text", "")
    if not isinstance(text, str) or not isinstance(piece.get("unread"), dict):
        return ""
    refs = _REFERENCE.findall(text)
    if len(refs) != 1 or re.search(r"""["“”‘`?]|\b(?:no|not|never|if|unless|example|hypothetical|maybe|possibly|would|might|could)\b|n['’]t\b""", text, re.I):
        return ""
    tips = [oid for oid in piece.get("unread", {}) if oid.startswith(refs[0].lower())]
    return tips[0] if len(tips) == 1 else ""


def candidate(its: Known, hand: Hand, repair: Repair) -> Repair:
    first = repair.before
    if not first or first.state != GO or repair.why or repair.successor or repair.earlier or repair.evidence or hand.about.get("integration"):
        return repair
    piece = hand.about["piece"]
    previous = named(piece)
    if not previous or previous == first.tip:
        return repair
    last = its.of(previous, first.writer)
    if not last or last.at < first.at or (last.unit, last.lead, last.repo) != (first.unit, first.lead, first.repo):
        return repair
    if (
        last.state != GO
        or last.reader != first.reader
        or first.reader[1] != readings.OURS + first.id
        or not first.ended < last.handed <= last.at <= last.began < last.ended < hand.at
        or not repair.points
        or piece.get("older")
        or not piece.get("mends")
        or not piece["mends"].get(hand.tip)
        or any(
            (one.writer, one.unit, one.lead, one.repo, one.base, one.ticket)
            != ((its.world.here, hand.thread), hand.unit, hand.lead, piece["repo"], piece["base"], hand.about.get("ticket"))
            or not one.form
            or one.replacement
            or one.also
            or not one.ticket
            or one.found
            or piece["unread"].get(one.tip) != [hand.tip]
            for one in (first, last)
        )
    ):
        return Repair(why=readings.UNKNOWN)
    plan = its.plan(hand.lead, hand.unit)
    bound = plan and (plan.lead, plan.unit, plan.target, plan.joined, plan.at)
    return repair._replace(withdrawn=last, evidence=digest([first, last, repair.points, hand.at, hand.about, bound]))


def _current(its: Known, hand: Hand, first: Reading, last: Reading) -> bool:
    world, piece = its.world, hand.about["piece"]
    line = world.newest[first.writer, hand.unit]
    tips = {first.tip, last.tip, hand.tip}
    return bool(
        not line.original
        and line.at == line.said == hand.at == hand.about["said"]
        and line.ticket == first.ticket
        and all(piece[k] == getattr(line, k) for k in ("text", "asked", "seen", "unchecked", "different", "file"))
        and world.led.get(first.writer) == hand.lead
        and 0 < world.noted.get(first.writer, 0) <= first.handed
        and not any(x.kind == desk.DONT and world.open(x) and (x.unit == hand.unit or first.writer in (x.sender, x.lead)) for x in world.asks)
        and not any(
            x != line and x.ready and (x.tip in tips or x.unit == hand.unit and desk.repo_of(world, x) == first.repo) and not world.dealt(x)
            for x in world.lines
        )
        and all(world.mark(f"own:{line.key}.{tip}").seen == at for tip, at in ((hand.tip, hand.at), (first.tip, first.handed), (last.tip, last.handed)))
        and not any(world.mark(f"own:{line.key}.{tip}").over for tip in tips)
        and not any(tip in tips and (sender, tip) != (first.writer, hand.tip) for sender, tip in its.repositories)
        and not its.of(hand.tip)
    )


def _reported(state: Path, hand: Hand, first: Reading, last: Reading) -> bool:
    sql = """SELECT p.at, p.kind, h.tip FROM desk_past p
             LEFT JOIN desk_handed h ON h.thread=p.thread AND h.unit=p.unit AND h.at=p.at
             WHERE p.thread=? AND p.unit=? AND p.lead=? AND p.at BETWEEN ? AND ?
             ORDER BY p.at LIMIT 6"""
    with migration_view.opened(desk.store(state)) as db:
        if not db:
            return False
        events = db.execute(sql, (hand.thread, hand.unit, join(hand.lead), first.handed, hand.at)).fetchall()
    if len(events) != 5 or any(kind != desk.FOLLOW for _, kind, _ in events):
        return False
    if [(at, tip) for at, _, tip in events[::2]] != [
        (first.handed, first.tip[: board.SHORT]),
        (last.handed, last.tip[: board.SHORT]),
        (hand.at, hand.tip[: board.SHORT]),
    ]:
        return False
    return first.began < events[1][0] < last.handed and last.began < events[3][0] < hand.at and not events[1][2] and not events[3][2]


def _issued(state: Path, hand: Hand, first: Reading, last: Reading) -> tuple[Row, Row, str] | None:
    sql = """SELECT r.id,h.about,h.over FROM json_each(?) k CROSS JOIN readings r ON r.id=k.value
               JOIN reading_hands h ON h.thread=r.thread AND h.unit=r.unit AND h.tip=r.tip AND h.lead=r.lead
              WHERE r.state='go' AND NOT r.halted AND r.own='' AND h.began=r.began AND h.over>=r.ended AND h.next=''
                AND h.at=json_extract(h.about,'$.said') AND h.at<=r.at AND r.at<=r.began"""
    with migration_view.opened(readings.store(state)) as db:
        if not db:
            return None
        rows = {key: (json.loads(raw), over) for key, raw, over in db.execute(sql, (json.dumps([first.id, last.id]),))}
        if len(rows) != 2 or rows[first.id][1] >= last.handed or rows[last.id][1] >= hand.at:
            return None
        pending = """SELECT thread,tip FROM reading_hands INDEXED BY reading_hands_open
                      WHERE over=0 AND (tip IN (?,?,?) OR (unit=? AND lead=?)) LIMIT 2"""
        if db.execute(pending, (first.tip, last.tip, hand.tip, hand.unit, join(hand.lead))).fetchall() != [(hand.thread, hand.tip)]:
            return None
        before = db.execute(
            """SELECT tip,state FROM readings INDEXED BY readings_unit
                            WHERE thread=? AND unit=? AND repo=? AND lead=? AND at<? AND state<>'void' ORDER BY at DESC LIMIT 1""",
            (hand.thread, hand.unit, first.repo, join(hand.lead), first.at),
        ).fetchone()
        if before and before[1] != GO:
            return None
    return rows[first.id][0], rows[last.id][0], before[0] if before else ""


def _scope(hand: Hand, first: Reading, last: Reading, original: Row, corrected: Row, branch: str) -> bool:
    piece = hand.about["piece"]
    folder = Path(piece["folder"])
    if not review_evidence.rooted(piece["folder"]) or folder.resolve() != folder or not branch:
        return False
    if own_changes.ask(folder, "--no-replace-objects", "rev-parse", "--show-toplevel", "--abbrev-ref", "HEAD").splitlines() != [str(folder), branch]:
        return False
    line = live.plan(folder).line
    if not line:
        return False
    main = own_changes.ask(folder, "rev-parse", "--verify", f"refs/heads/{line}^{{commit}}").strip()
    tips = [first.tip, last.tip, hand.tip]
    published, _ = own_changes.published(folder, own_changes.lines_of(folder), ())
    if own_changes.commits(folder, tips, [first.base, main, *published]).keys() != set(tips):
        return False
    earlier = original["piece"]
    later = corrected["piece"]
    if named(later) != first.tip or later["unread"].get(first.tip) != [last.tip]:
        return False
    refs = [_REFERENCE.search(p["text"]) for p in (later, piece)]
    if set(own_changes.here(folder, [m[1].lower() for m in refs if m])) != set(tips[:2]):
        return False
    if any(not re.search(r"\b" + re.escape(one.id) + r"\b", p["text"]) for one, p in ((first, later), (last, piece))):
        return False
    if not piece["asked"] or not piece["around"] or later["mends"] != {last.tip: piece["mends"][hand.tip]}:
        return False
    current = live.between(folder, first.base, hand.tip)
    previous = live.between(folder, first.base, last.tip)
    initial = live.between(folder, first.base, first.tip)
    for tip, data, changes in zip(tips, (earlier, later, piece), (initial, previous, current), strict=True):
        if (
            data["tip"] != tip
            or data["older"]
            or changes.keys() != {tip}
            or changes[tip].parents != [first.base]
            or any(data[k] != piece[k] for k in ("base", "repo", "folder", "asked"))
            or data["mends"] != {tip: older_git.mended(changes[tip].text)}
            or not changes[tip].files
            or sorted(changes[tip].files) != sorted(piece["around"][0][1])
            or data["around"][0] != piece["around"][0]
        ):
            return False
    return True


def history(state: Path, its: Known, hand: Hand, repair: Repair, there: Callable[[str, Row], Row]) -> str:
    first, last = repair.before, repair.withdrawn
    if not first or not last or not _current(its, hand, first, last):
        return ""
    project = hand.about["project"]
    folder = hand.about["piece"]["folder"]
    if (project, first.repo) not in review_evidence.projects_here(state) or not review_evidence.writer_projects([hand.thread], time.monotonic() + 1).get(
        (hand.thread, project, folder)
    ):
        return ""
    issued = _issued(state, hand, first, last)
    if not issued or not _reported(state, hand, first, last):
        return ""
    original, corrected, prior = issued
    line = its.world.newest[first.writer, hand.unit]
    if not _scope(hand, first, last, original, corrected, line.branch):
        return ""
    called = neighbours.name_here(state) if first.reader[0] != its.world.here else ""
    expected: dict[str, str] = {}
    for one, about, previous in ((first, original, first._replace(tip=prior) if prior else None), (last, corrected, first)):
        version = readings.recorded_version(about["order"], one)
        if (
            any(about[k] != hand.about[k] for k in ("project", "ticket"))
            or about.get("merged")
            or about.get("integration")
            or not version
            or about["order"] != {one.id: [], "form": {one.id: version}}
            or one.handed != about["said"]
            or one.model != f"{one.target['providerInstanceId']}/{one.target['model']}"
        ):
            return ""
        fields: Row = {**about["piece"], "folder": Path(folder)}
        piece = readings.Piece(**fields)
        step = readings.Step("", before=first if one == last else None, last=previous, had=tuple(piece.unread))
        task = reading_order.replay(one.id, hand.unit, piece, step, called, version=version)
        if one == last:
            task = readings.remind(task, one.id, repair.points)
        expected[one.id] = task
    return review_evidence.history(state, last, hand, its.world.at, there, expected=expected)


def seal(first: Reading, last: Reading) -> list[str]:
    def fields(one: Reading) -> tuple[object, ...]:
        return (
            one.id,
            one.writer[1],
            one.unit,
            join(one.lead),
            one.repo,
            one.base,
            one.tip,
            join(one.reader),
            one.at,
            one.began,
            one.ended,
            one.model,
            one.target,
            one.found,
        )

    return [last.id, digest([fields(first), fields(last)])]


def intact(db: sqlite3.Connection, grants: Collection[Row]) -> set[str]:
    required = dict[str, tuple[str, tuple[str, str]]]()
    for grant in grants:
        match grant.get("withdrawn"):
            case [str(last), str(stamp)]:
                required[grant["id"]] = grant["fix"], (last, stamp)
            case _:
                continue
    if not required:
        return set()
    query = """SELECT r.id,r.thread,r.unit,r.lead,r.repo,r.base,r.tip,r.reader,r.at,r.began,r.ended,r.model,r.target,r.found
                 FROM json_each(?) k CROSS JOIN readings r ON r.id=k.value
                WHERE r.state='go' AND NOT r.halted AND r.own='' """
    ids = {key for first, (last, _) in required.values() for key in (first, last)}
    rows = {key: (key, *fields, json.loads(target), json.loads(found)) for key, *fields, target, found in db.execute(query, (json.dumps(sorted(ids)),))}
    return {key for key, (first, (last, stamp)) in required.items() if first in rows and last in rows and stamp == digest([rows[first], rows[last]])}
