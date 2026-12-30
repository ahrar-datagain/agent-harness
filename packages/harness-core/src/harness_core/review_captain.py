from __future__ import annotations

import json
import re
import sys
import time
from collections import Counter
from collections.abc import Collection, Sequence
from contextlib import suppress
from pathlib import Path
from secrets import token_hex
from typing import Final, NamedTuple

from harness_core import (
    calm_git,
    desk,
    handed,
    kept_messages,
    migration_view,
    neighbours,
    older_git,
    own_changes,
    paths,
    readings,
    review_evidence,
    review_repairs,
    review_successor,
    threads,
    who_hears,
    who_read,
)
from harness_core.neighbours import Row
from harness_core.neighbours_list import digest
from harness_core.threads import Address

_FULL: Final = re.compile("[0-9a-f]{40}|[0-9a-f]{64}")
_WAIT: Final = "The current hand-in, captain or original LOW evidence could not be verified. No decision was made."


class Check(NamedTuple):
    receipt: str
    originals: Row


def key(line: desk.Line) -> str:
    return "low." + digest([line.sender, line.lead, line.unit, line.at, line.tip, line.branch, line.ticket])


def _current(its: readings.Known, tip: str, originals: Row | None = None) -> desk.Line | None:
    world = its.world
    matches = [x for x in world.lines if x.ready and x.tip == tip and not world.dealt(x)]
    if len(matches) != 1 or world.trouble or its.of(tip) or tip in its.successors:
        return None
    line = matches[0]
    writer, captain, unit = line.sender, line.lead, line.unit
    repo = desk.repo_of(world, line)
    lead = world.now((desk.PART, repo))
    people = {writer, captain, lead}
    plan = its.plan(captain, unit)
    if (
        not repo
        or not line.ticket
        or line.original
        or world.newest.get((writer, unit)) != line
        or len(people) != 3
        or repo not in world.repos.get(writer, ())
        or who_hears.subject_captain(world, writer) != captain
        or who_hears.leads(world, captain) != lead
        or who_hears.uncertain(world, writer, captain)
        or any(x.writer in (writer, captain) and x.when > line.said for x in world.words)
        or any(
            world.now(p) != p
            or p not in world.states
            or world.states[p] in threads.BY_HAND
            or p in world.done
            or p in world.moving
            or p in world.queue_held
            or p in world.children
            for p in people
        )
        or any(
            m in world.unread
            or m in world.unseen
            or m in world.lost
            or world.machines.get(m, "unknown")
            or not 0 <= world.at - world.listed.get(m, 0) < neighbours.SILENT_S
            for m, _ in people
            if m != world.here
        )
        or any(x.ready and x.unit == unit and x.sender != writer and not world.dealt(x) and desk.repo_of(world, x) == repo for x in world.lines)
        or any(x.kind == desk.DONT and world.open(x) and (x.unit == unit or writer in (world.now(x.sender), world.now(x.lead))) for x in world.asks)
        or its.stopped(captain, unit)
        or its.stopped(lead, unit)
        or plan
        and (not plan.target or plan.joined)
        or any(r.state in (readings.FIX, readings.OPEN) for r in its.piece(writer, captain, unit, repo, ()))
    ):
        return None
    if originals:
        held = {x.unit for x in world.asks if x.kind == desk.DONT and world.open(x)}
        stopped = {x.unit for x in its.stops if x.unit}
        for source, (order, original) in originals.items():
            prior = its.of(source)
            if original in held or original in stopped and its.stopped(captain, original):
                return None
            if prior and (prior.id, prior.state, prior.lead, prior.unit, prior.repo) != (order, readings.GO, captain, original, repo):
                return None
    return line


def _recorded(state: Path, hand: readings.Hand, sources: Sequence[review_repairs.Source]) -> bool:
    local = [x for x in sources if not x.evidence]
    if not local:
        return True
    query = """SELECT count(*) FROM json_each(?) k
                 CROSS JOIN reading_findings f ON f.repo = ? AND f.number = k.value ->> 0 AND f.reading = k.value ->> 1
                 JOIN readings r ON r.id = f.reading AND r.tip = f.tip AND r.reader = f.reader AND r.thread = f.writer
                 JOIN reading_hands h ON h.thread = r.thread AND h.tip = r.tip AND h.unit = r.unit AND h.lead = r.lead
                WHERE r.state = 'go' AND NOT r.halted AND r.ended = f.at AND r.lead = ? AND r.repo = f.repo
                  AND f.tip = k.value ->> 2 AND f.writer = k.value ->> 3 AND f.reader = k.value ->> 4 AND f.weight = 'LOW' AND f.what = k.value ->> 6
                  AND h.about ->> '$.project' = ? AND h.about ->> '$.piece.repo' = r.repo AND h.about ->> '$.piece.tip' = r.tip
                  AND h.about ->> '$.piece.base' = r.base AND h.at > 0 AND h.at <= h.about ->> '$.said' AND h.about ->> '$.said' <= r.at"""
    with migration_view.opened(readings.store(state)) as db:
        params = json.dumps(local), hand.about["piece"]["repo"], "\t".join(hand.lead), hand.about["project"]
        return bool(db and db.execute(query, params).fetchone()[0] == len(local))


def _prior(its: readings.Known, line: desk.Line, sources: Sequence[review_repairs.Source]) -> list[str]:
    world = its.world
    ids, tips = Counter(x.id for x in its.readings), Counter(x.tip for x in its.readings if x.state != readings.VOID)
    found: list[str] = []
    for source in sources:
        old = its.of(source.tip)
        if (
            not old
            or old.id != source.reading
            or ids[old.id] != 1
            or tips[old.tip] != 1
            or old.state != readings.GO
            or old.found
            or not old.began
            or not old.ended
            or not old.handed
            or (old.ticket, old.lead, old.repo) != (line.ticket, line.lead, desk.repo_of(world, line))
            or not _FULL.fullmatch(old.tip)
            or not _FULL.fullmatch(old.base)
            or not old.reader[0]
            or not re.fullmatch(readings.OURS + "[0-9a-f]{8}", old.reader[1])
            or old.reader in (old.writer, line.lead, line.sender)
            or old.replacement
            and not old.receipt
            or source.weight != "LOW"
            or not source.what
            or not source.evidence
            and old.writer != line.sender
        ):
            return []
        issued = old if old.writer[0] == world.here else old._replace(when=0, handed=0, ended=0)
        found.append(digest([source, issued]))
    return found


def _refused(words: Collection[who_read.Word], commits: Collection[str]) -> bool:
    refused = {name.rpartition("..")[2] for w in words if not w.yes for name in w.ids}
    return bool(refused and any(oid[:n] in refused for oid in commits for n in range(7, len(oid) + 1)))


def _proof(state: Path, tip: str, expected: str) -> Row:
    from harness_core import fresh_readers

    pending = fresh_readers.low_repair(state, tip)
    if not pending:
        return {}
    its, hand, marks, sources = pending
    orders = {src.reading for src in sources}
    originals = {x.tip: (x.id, x.unit) for x in its.readings if x.id in orders}
    if not who_hears.fresh(its.world) or not (line := _current(its, tip, originals)) or key(line) != expected:
        return {}
    piece = hand.about["piece"]
    folder, base = Path(piece["folder"]), piece["base"]
    if (
        not marks
        or not all(marks.values())
        or set(marks) != {tip, *piece["older"]}
        or piece["tip"] != tip
        or not _FULL.fullmatch(base)
        or not hand.about.get("project")
        or hand.about.get("ticket") != line.ticket
        or hand.about.get("said") != line.said
        or (hand.thread, hand.about["project"], str(folder)) not in review_evidence.writer_projects([hand.thread], time.monotonic() + 1)
        or not _recorded(state, hand, sources)
        or own_changes.identity(folder) != piece["repo"]
        or calm_git.look(folder, "rev-parse", "--verify", "HEAD").decode().strip() != tip
        or calm_git.look(folder, "rev-parse", "--abbrev-ref", "HEAD").decode().strip() != line.branch
        or not (proof := _prior(its, line, sources))
        or _refused(who_read.known(state, its.world.at)[0], [*marks, *(s.tip for s in sources)])
    ):
        return {}
    return {
        "base": base,
        "marks": marks,
        "findings": [review_repairs.point(x) for x in sources],
        "originals": originals,
        "proof": digest([expected, its.world.noted.get(line.sender), hand.at, hand.about, proof]),
    }


def _local(state: Path, tip: str, originals: Row | None = None) -> desk.Line | None:
    here = threads.machine()
    world = desk.world(state, here)
    if not who_hears.fresh(world):
        return None
    return _current(readings.known(state, world, world.at, [tip]), tip, originals)


def _args(line: desk.Line) -> list[str]:
    return ["harness", "desk", "check-low", line.unit, line.sender[1], line.tip]


def answer(state: Path, ask: Row) -> Row:
    if ask["machine"] != threads.machine() or not _FULL.fullmatch(ask["tip"]):
        return {}
    tip = ask["tip"]
    if "receipt" in ask:
        line = _local(state, tip, ask["originals"])
        if not line or line.lead[0] != threads.machine() or key(line) != ask["key"]:
            return {}
        with migration_view.opened(desk.store(state)) as db:
            if db is None:
                return {}
            row = db.execute("SELECT said FROM desk_marks WHERE what = ?", (key(line),)).fetchone()
        if not row or not row[0] or row[0] != ask["receipt"]:
            return {}
        stamp, _, command = row[0].partition(":")
        args = review_successor.completed(line.lead, command)
        prefix = [*_args(line), "--only"]
        only = args[len(prefix) :]
        if args[: len(prefix)] != prefix or digest(only) != stamp:
            return {}
        result: Row = {"only": only}
    else:
        result = _proof(state, tip, ask["key"])
    return {"request": digest(ask), "reply": result}


def _ask(state: Path, line: desk.Line, receipt: str = "", originals: Row | None = None) -> Row:
    machine = (line.lead if receipt else line.sender)[0]
    place = "" if machine == threads.machine() else kept_messages.places(state).get(machine)
    if place is None:
        return {}
    ask: Row = {"machine": machine, "key": key(line), "tip": line.tip, "nonce": token_hex(8)}
    if receipt:
        ask.update(receipt=receipt, originals=originals)
    reply: Row = handed.there(paths.resolve(), place, {"do": "reader-stands", "readers": [], "check_low": ask}).get("check_low", {})
    return reply["reply"] if "request" in reply and reply["request"] == digest(ask) else {}


def _inspect(root: Path, line: desk.Line, proof: Row, only: list[str] | None) -> Row:
    base, marks = proof["base"], proof["marks"]
    if not _FULL.fullmatch(base) or not proof["proof"] or not proof["findings"]:
        return {}
    patch = calm_git.look(
        root,
        "--no-replace-objects",
        "log",
        "--reverse",
        "--no-color",
        "--no-renames",
        "--full-index",
        "--ignore-submodules=none",
        "-p",
        "--format=%x00%H%x00%P%x00%B%x00",
        f"{base}..{line.tip}",
        "--",
    ).decode()
    inspection = digest([key(line), proof, patch])
    if only is not None and (not only or only[0] != inspection):
        return {}
    parts = iter(patch.split("\0")[1:])
    shown: list[str] = []
    seen: set[str] = set()
    index, previous = 0, base
    for oid, parent, body, diff in zip(parts, parts, parts, parts, strict=True):
        numbers = older_git.mended(body)
        if not numbers or marks.get(oid) != numbers or parent != previous:
            return {}
        previous = oid
        seen.add(oid)
        shown.append(f"{oid}\n{body}")
        required, covered = set(numbers), set[str]()
        files = re.split("(?m)^diff --git ", diff)[1:]
        if not files:
            return {}
        for file in files:
            head, *hunks = re.split("(?m)^@@ ", file)
            if not hunks:
                return {}
            shown.append("diff --git " + head)
            for hunk in hunks:
                index += 1
                shown.append(f"[{index}] @@ {hunk}")
                if only is not None:
                    if index >= len(only) or not only[index].startswith(f"{index}="):
                        return {}
                    ids = only[index].partition("=")[2].split("+")
                    if len(set(ids)) != len(ids) or not required.issuperset(ids):
                        return {}
                    covered.update(ids)
        if only is not None and covered != required:
            return {}
    if previous != line.tip or seen != set(marks) or only is not None and len(only) != index + 1:
        return {}
    return {"inspection": inspection, "base": base, "findings": proof["findings"], "diff": "".join(shown)}


def check(state: Path, mine: Address, unit: str, writer: str, tip: str, only: list[str] | None) -> Row:
    denied = desk.No("reading_low", _WAIT)
    if not _FULL.fullmatch(tip) or not (line := _local(state, tip)) or (line.lead, line.unit, line.sender[1]) != (mine, unit, writer):
        raise denied
    command = review_successor.command_origin(mine, "check-low")
    if not command or only is not None and ["harness", *sys.argv[1:]] != [*_args(line), "--only", *only]:
        raise desk.No("reading_low", "Run the exact desk command directly in the assigned captain's T3 thread.")
    proof = _ask(state, line)
    if not proof or _refused(who_read.known(state, time.time())[0], [*proof["marks"], *proof["originals"]]):
        raise denied
    result = _inspect(Path.cwd(), line, proof, only)
    if not result:
        raise desk.No(
            "reading_low", "Inspect the full current range. Every hunk must be covered by its verified LOW findings. Any other change needs independent review."
        )
    if only is None:
        return result
    now = time.time()
    with readings.writing(state), desk.writing(state) as db, neighbours.writing(state):
        if not (latest := _local(state, tip, proof["originals"])) or key(line) != key(latest) or review_successor.command_origin(mine, "check-low") != command:
            raise denied
        raw = f"{digest(only)}:{command}"
        added = db.execute("INSERT OR IGNORE INTO desk_marks(what,seen,over,said,first,at) VALUES(?,?,?,?,?,?)", (key(line), now, now, raw, now, now)).rowcount
        if not added:
            raise desk.No("reading_low", "A decision for this hand-in is already recorded. Nothing changed.")
    desk.spread(state, now)
    return {"tip": tip, "inspection": result["inspection"]}


def accepts(state: Path, root: Path, its: readings.Known, words: Sequence[who_read.Word], line: desk.Line, commits: Collection[str]) -> Check | None:
    with suppress(*readings.broken()):
        receipt = its.world.mark(key(line)).said
        if not receipt or desk.repo_of(its.world, line) != own_changes.identity(root):
            return None
        proof = _ask(state, line)
        if (
            not proof
            or set(proof["marks"]) != set(commits)
            or _current(its, line.tip, proof["originals"]) != line
            or _refused(words, [*commits, *proof["originals"]])
        ):
            return None
        decision = _ask(state, line, receipt, proof["originals"])
        if decision and decision["only"] and _inspect(root, line, proof, decision["only"]):
            return Check(receipt, proof["originals"])
    return None


def still(its: readings.Known, line: desk.Line, check: Check, repo: str) -> bool:
    return (
        its.world.mark(key(line)).said == check.receipt
        and desk.repo_of(its.world, line) == repo
        and (latest := _current(its, line.tip, check.originals)) is not None
        and key(latest) == key(line)
    )
