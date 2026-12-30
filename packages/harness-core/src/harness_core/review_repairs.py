from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from itertools import batched
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import desk, migration_view, neighbours, older, older_git, older_read, older_take, own_changes, parity, readings, threads, who_hears
from harness_core.neighbours_list import digest
from harness_core.readings import CAPTAIN, FIX, GO, UNKNOWN, Hand, Known, Reading, Repair

type Marks = Mapping[str, Sequence[str]]
type Key = tuple[str, str]

_ISSUED: Final = "issued:"
UNVERIFIED: Final = "the older reservation no longer matches the review evidence, possibly after a clock change"


class Source(NamedTuple):
    number: str
    reading: str
    tip: str
    writer: str
    reader: str
    weight: str
    what: str
    evidence: str = ""
    earlier: str = ""
    included: tuple[str, ...] = ()


def findings(one: Reading, project: str, answer: str) -> list[Source]:
    if re.findall(r"VERDICT ([a-f0-9]{8}) (?:GO|FIX) ([0-9a-f]{40,64})", answer.replace("*", "").replace("`", "")) != [(one.id, one.tip)]:
        return []
    results: dict[str, Source] = {}
    for item in older_read.parse(answer, reading=one).faults:
        if item.piece is None or item.base and not one.tip.startswith(item.base):
            continue
        number = older.number(project, older_take.piece_of(item, one), item.what[:3000])
        if number not in results or results[number].weight == "LOW":
            place = f"{item.path}:{item.line} " if item.path else ""
            results[number] = Source(number, one.id, one.tip, one.writer[1], "\t".join(one.reader), item.weight, place + item.what[:3000])
    return list(results.values())


def remember(db: sqlite3.Connection, sources: Collection[Source], now: float) -> None:
    if not sources:
        return
    db.execute(
        """INSERT OR IGNORE INTO reading_findings(repo, number, reading, tip, writer, reader, weight, what, at)
           SELECT r.repo, s.value ->> 0, r.id, r.tip, r.thread, r.reader, s.value ->> 5, s.value ->> 6, r.ended
             FROM json_each(?) s CROSS JOIN readings r ON r.id = s.value ->> 1
            WHERE r.tip = s.value ->> 2 AND r.thread = s.value ->> 3 AND r.reader = s.value ->> 4
              AND r.state IN ('go', 'fix') AND r.ended = ?""",
        (json.dumps(list(sources)), now),
    )


def from_commits(folder: Path, repo: str, hands: Sequence[Hand]) -> dict[Key, Marks]:
    wanted = {oid for hand in hands for oid in [hand.tip, hand.about["piece"]["base"], *hand.about["piece"]["older"]]}
    here = own_changes.here(folder, [oid for oid in wanted if re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", oid)])
    if not here or own_changes.identity(folder) != repo:
        return {}
    raw = parity.read(
        folder, "log", "--stdin", "--no-walk=unsorted", "--no-show-signature", "-z", "--format=%H%x00%T%x00%P%x00%B", data="\n".join(here).encode()
    )
    commits = {oid: (tree, parents.split(), body) for oid, tree, parents, body in batched(raw.decode(errors="replace").split("\0")[:-1], 4, strict=True)}
    found: dict[Key, Marks] = {}
    for hand in hands:
        piece = hand.about["piece"]
        base = piece["base"]
        group = {hand.tip, *piece["older"]}
        if base not in commits or not group <= commits.keys() or piece["tip"] != hand.tip:
            continue
        at = hand.tip
        while at in group and at != base and commits[at][1]:
            at = commits[at][1][0]
        if at != base:
            continue
        earlier = [base]
        while earlier:
            if (oid := earlier.pop()) in group:
                group.remove(oid)
                earlier.extend(commits[oid][1])
        found[hand.thread, hand.tip] = {
            oid: older_git.mended(body)
            for oid in group
            for tree, parents, body in [commits[oid]]
            if len(parents) != 1 or parents[0] not in commits or commits[parents[0]][0] != tree
        }
    return found


def requests(state: Path, hands: Collection[Hand]) -> dict[Key, Marks]:
    found: dict[Key, Marks] = {}
    legacy: defaultdict[str, list[Hand]] = defaultdict(list)
    for hand in hands:
        if hand.over:
            continue
        piece = hand.about["piece"]
        if piece.get("mends") is None:
            legacy[piece["repo"]].append(hand)
        elif integration := hand.about.get("integration"):
            found[hand.thread, hand.tip] = {**integration.get("mends", {}), **piece["mends"]}
        else:
            found[hand.thread, hand.tip] = piece["mends"]
    repos = older.repositories(state) if legacy else {}
    for repo, group in legacy.items():
        with suppress(*readings.broken()):
            folder = repos.get(repo) or Path(group[0].about["piece"]["folder"])
            found.update(from_commits(folder, repo, group))
    return found


def sources(state: Path, hands: Collection[Hand], marks: Mapping[Key, Marks]) -> tuple[dict[Key, list[Source]], set[str]]:
    wanted = {(hand.about["piece"]["repo"], number) for hand in hands for names in marks.get((hand.thread, hand.tip), {}).values() for number in names}
    found: defaultdict[Key, list[Source]] = defaultdict(list)
    with migration_view.opened(readings.store(state)) as db:
        if not db or not db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'reading_findings'").fetchone():
            return {}, set()
        if wanted:
            query = """SELECT f.repo, f.number, CASE WHEN f.at=r.ended THEN f.reading ELSE '' END, f.tip, f.writer, f.reader, f.weight, f.what
                         FROM json_each(?) k CROSS JOIN reading_findings f ON f.repo = k.value ->> 0 AND f.number = k.value ->> 1
                         LEFT JOIN readings r ON r.id=f.reading"""
            for repo, *row in db.execute(query, (json.dumps(sorted(wanted)),)):
                source = Source(*row)
                found[repo, source.number].append(source)
        query = """SELECT r.id FROM json_each(?) k CROSS JOIN readings r INDEXED BY readings_once ON r.tip = k.value
                    WHERE r.state <> 'void' AND EXISTS (SELECT 1 FROM reading_findings f WHERE f.reading = r.id AND f.weight <> 'LOW')"""
        keep = {row[0] for row in db.execute(query, (json.dumps([h.tip for h in hands]),))}
    return found, keep


def separate(state: Path, its: Known) -> set[Key]:
    parts = older.parts(state, its.world)
    board = next(iter(parts.values())).get("board", {})
    found = {(repo, number) for number, repo in board.get("separate", {}).items() if repo}
    pending = [word for part in parts.values() for word in older.told(part).values() if word.kind == older.FOUND]
    found.update((word.repo, word.id) for word in pending if older.separate(word))
    return found - {(word.repo, word.id) for word in pending if word.piece}


def submitted(its: Known, hand: Hand) -> bool:
    world = its.world
    writer, lead = (world.here, hand.thread), hand.lead
    line = world.newest.get((writer, hand.unit))
    return bool(
        line
        and line.ready
        and line.sender == writer
        and line.lead == lead
        and line.tip == hand.tip
        and not world.dealt(line)
        and desk.repo_of(world, line) == hand.about["piece"]["repo"]
        and who_hears.leads(world, writer) == lead
        and world.now(writer) == writer
        and world.now(lead) == lead
        and writer in world.states
        and world.states[writer] not in threads.BY_HAND
        and writer not in world.done
        and writer not in world.moving
        and writer not in world.queue_held
    )


def _pair(its: Known, hand: Hand, marks: Marks, orders: list[tuple[Source, Reading]]) -> tuple[Reading, readings.Earlier] | None:
    if len(orders) != 2:
        return None
    (a, first), (b, last) = orders
    if first.state == FIX:
        (a, first), (b, last) = (b, last), (a, first)
    if (
        first.state != GO
        or last.state != FIX
        or b.earlier != first.id
        or not a.evidence
        or not b.evidence
        or first.ended >= last.when
        or sum(x.tip in (first.tip, last.tip) and x.state in (GO, FIX) for x in its.readings) != 2
        or a.weight != "MEDIUM"
        or b.weight != "MEDIUM"
        or not hand.about.get("ticket")
        or not hand.about.get("project")
        or first.reader in (last.reader, hand.lead, first.writer)
        or any((x.writer, x.unit, x.lead, x.ticket) != ((its.world.here, hand.thread), hand.unit, hand.lead, hand.about["ticket"]) for x in (first, last))
        or any(x.replacement == "invalid" for x in (first, last))
    ):
        return None
    earlier = [oid for oid, names in marks.items() if a.number in names]
    later = [oid for oid, names in marks.items() if b.number in names]
    if len(earlier) != 1 or len(later) != 1:
        return None
    left, right = earlier[0], later[0]
    if list(marks[left]) != [a.number] or list(marks[right]) != [b.number] or {first.tip, left} != set(b.included):
        return None
    if len({first.tip, left, last.tip, right}) != 4 or not {first.tip, left, last.tip, right} <= set(hand.about["piece"]["older"]) | {hand.tip}:
        return None
    return last, readings.Earlier(first, left, right)


def _follow(its: Known, hand: Hand, marks: Marks, orders: list[tuple[Source, Reading]]) -> tuple[Reading, readings.Earlier] | None:
    ordered = sorted(orders, key=lambda item: item[1].when)
    pair = _pair(its, hand, marks, ordered[:2])
    if not pair or not ordered[2:]:
        return pair
    refused, earlier = pair
    project_name = its.issuer_projects.get(refused.id)
    if not project_name:
        return None
    counts = Counter(x.id for x in its.readings)
    tips = Counter(x.tip for x in its.readings if x.state in (GO, FIX))
    for _, one in ordered:
        if counts[one.id] != 1 or counts[one.reader[1].removeprefix(readings.OURS)] > 1 or tips[one.tip] != 1:
            return None
    corrections: dict[str, str] = {}
    for oid, names in marks.items():
        for number in names:
            if number in corrections or len(names) != 1:
                return None
            corrections[number] = oid
    older = set(hand.about["piece"]["older"])
    covered = {oid: list(marks[oid]) for oid in (earlier.first, earlier.second)}
    readers = {refused.reader, earlier.order.reader}
    previous = refused
    following: list[readings.Correction] = []
    for source, one in ordered[2:]:
        commit = corrections[source.number]
        if (
            one.state != FIX
            or not one.found
            or source.weight != "MEDIUM"
            or one.when <= previous.ended
            or one.tip not in older
            or (commit != hand.tip and commit not in older)
            or (one.writer, one.unit, one.lead, one.ticket) != (refused.writer, refused.unit, refused.lead, refused.ticket)
            or one.reader in (one.writer, one.lead)
        ):
            return None
        if one.reader != previous.reader:
            received = its.reviewed.get((hand.thread, one.tip))
            if (
                one.reader in readers
                or one.reader[1] != readings.OURS + one.id
                or one.replacement != previous.id
                or not one.receipt
                or not received
                or not received.project_id
                or received.mends != covered
            ):
                return None
            readers.add(one.reader)
        elif not following or one.receipt or one.replacement:
            return None
        following.append(readings.Correction(one, commit, point(source)))
        covered[commit] = [source.number]
        previous = one
    return previous, earlier._replace(refused=refused, following=tuple(following), project_name=project_name)


def point(source: Source) -> str:
    return f"{source.weight} {source.number} from {source.reading} on {source.tip}: {source.what}"


def _refusal(its: Known, hand: Hand, previous: Reading, older: set[str], tip: str, key: str, stamp: str) -> Reading | None:
    one = its.of(tip)
    checked = its.reviewed.get((hand.thread, tip))
    if (
        not one
        or one.state != FIX
        or one.id != key
        or not one.found
        or sum(x.id == key or x.tip == tip and x.state != readings.VOID for x in its.readings) != 1
        or not checked
        or checked.refusal != stamp
        or not checked.integration
        or checked.project_id != hand.about.get("project")
        or checked.older != frozenset(older)
        or (one.writer, one.unit, one.lead, one.repo, one.ticket, one.base)
        != (previous.writer, previous.unit, previous.lead, previous.repo, previous.ticket, hand.about["piece"]["base"])
        or not previous.ended <= one.handed <= one.when <= one.began <= one.ended <= hand.about["said"]
        or one.reader in (one.writer, hand.lead)
        or its.world.now(one.reader) != one.reader
        or one.replacement == "invalid"
    ):
        return None
    if previous.state == GO or one.reader != previous.reader:
        if one.reader[1] != readings.OURS + one.id:
            return None
        if previous.state == FIX and (one.replacement != previous.id or not one.receipt):
            return None
    return one


def _integration(its: Known, hand: Hand, orders: list[tuple[Source, Reading]]) -> Repair:
    saved = hand.about["integration"]
    piece = hand.about["piece"]
    prior = {number for names in saved["mends"].values() for number in names}
    pair = _follow(its, hand, saved["mends"], [(s, one) for s, one in orders if s.number in prior])
    if not pair:
        return Repair(why=UNKNOWN)
    owner, earlier = pair
    parent = its.of(saved.get("parent", ""))
    reviewed = its.reviewed.get((hand.thread, saved.get("parent", "")))
    if (
        not earlier.refused
        or not parent
        or parent.state != GO
        or not reviewed
        or not reviewed.approved_project
        or reviewed.approved_project != hand.about.get("project")
        or reviewed.mends != saved.get("mends")
        or (piece["base"], parent.id) != (saved.get("base"), saved.get("order"))
        or (parent.writer, parent.unit, parent.lead, parent.repo, parent.ticket) != (owner.writer, owner.unit, owner.lead, owner.repo, owner.ticket)
        or parent.replacement != owner.id
        or not parent.receipt
        or not owner.ended <= parent.when <= parent.began <= parent.ended <= hand.about["said"]
        or its.world.now(parent.reader) != parent.reader
        or parent.reader in (parent.writer, hand.lead)
        or sum(one.id == parent.id or one.tip == parent.tip and one.state != readings.VOID for one in its.readings) != 1
        or its.stopped(hand.lead, hand.unit)
        or its.world.trouble
        or not submitted(its, hand)
    ):
        return Repair(why=UNKNOWN)
    covered = [earlier.order, earlier.refused, *(step.order for step in earlier.following), parent]
    older = set(reviewed.older) | {parent.tip}
    current = {s.number: (s, one) for s, one in orders if s.number not in prior}
    points: list[str] = []
    marks = piece["mends"]
    returns: list[list[str]] = saved.get("returns", [])
    if type(returns) is not list or any(type(row) is not list or len(row) != 3 or not all(type(x) is str for x in row) for row in returns):
        return Repair(why=UNKNOWN)
    revisions = [tip for tip, _, _ in returns] + [hand.tip]
    if revisions[0] != saved.get("tip") or marks.get(revisions[0]) != [] or marks.keys() != set(revisions):
        return Repair(why=UNKNOWN)
    before = None
    for (tip, key, stamp), target in zip(returns, revisions[1:], strict=True):
        before = _refusal(its, hand, covered[-1], older, tip, key, stamp)
        if not before:
            return Repair(why=UNKNOWN)
        covered.append(before)
        older.add(tip)
        for number in marks[target]:
            link = current.pop(number, None)
            if not link or link[1] != before:
                return Repair(why=UNKNOWN)
            points.append(point(link[0]))
    if older != set(piece["older"]) or current or readings.receipts(covered) != saved.get("receipts"):
        return Repair(why=UNKNOWN)
    proof = digest([hand.thread, hand.tip, hand.unit, hand.lead, hand.about, [source for source, _ in orders]])
    prefix = ""
    if before:
        plan = its.plan(hand.lead, hand.unit)
        if hand.next and not str(hand.next.get("evidence", "")).startswith(_ISSUED):
            proof = digest([proof, plan and (plan.lead, plan.unit, plan.target, plan.joined, plan.when)])
        else:
            prefix = _ISSUED
            proof = digest([proof, prefix, plan and (plan.lead, plan.unit, plan.target, plan.joined, plan.at)])
    evidence = prefix + digest([proof, covered])
    if before and not prefix and re.fullmatch("[0-9a-f]{16}", str(hand.next.get("evidence", ""))) and evidence != hand.next["evidence"]:
        return Repair(why=f"{UNVERIFIED}. Check delivery before withdrawing or retrying with `harness readings --reservation {hand.tip}`")
    return Repair(before, points=tuple(points), evidence=evidence, covered=tuple(covered))


def resolve(its: Known, hand: Hand, marks: Marks | None, links: Mapping[Key, list[Source]], independent: set[Key]) -> Repair:
    if marks is None:
        return Repair(why=UNKNOWN)
    integration = hand.about.get("integration")
    if integration and not integration.get("mends"):
        return Repair(why=UNKNOWN)
    older = set(hand.about["piece"]["older"])
    for tip in older:
        if not (reviewed := its.reviewed.get((hand.thread, tip))) or reviewed.approved_project:
            continue
        covered = reviewed.mends
        if covered.keys() <= older and any(marks.get(oid) != names for oid, names in covered.items()):
            return Repair(why=UNKNOWN)
    needed = [names for oid, names in marks.items() if integration or not (prior := its.of(oid)) or prior.state != GO]
    numbers = {number for names in needed for number in names}
    if not numbers:
        return Repair(why=UNKNOWN) if integration else Repair()
    repo = hand.about["piece"]["repo"]
    orders: list[tuple[Source, Reading]] = []
    check: list[str] = []
    verified: list[Source] = []
    other = not all(needed)
    for number in sorted(numbers):
        key = repo, number
        matches = links.get(key, [])
        if key in independent and not matches:
            other = True
            continue
        if len(matches) != 1 or key in independent:
            return Repair(why=UNKNOWN)
        source = matches[0]
        writer = (its.world.here, source.writer)
        if source.evidence and source.weight == "LOW" and "\t" in source.writer:
            writer = neighbours.address(source.writer)
        one = its.of(source.tip, writer)
        if (
            not one
            or one.state not in (GO, FIX)
            or one.repo != repo
            or one.id != source.reading
            or writer != (its.world.here, hand.thread)
            and not source.evidence
            or one.reader != neighbours.address(source.reader)
            or not one.ended
            or one.ended > hand.about.get("said", hand.at)
            or its.world.now(one.writer) != one.writer
            or its.world.now(one.reader) != one.reader
        ):
            return Repair(why=UNKNOWN)
        if source.evidence:
            if its.stopped(its.world.now(one.lead), one.unit):
                return Repair(why=readings.STOPPED)
            if one.reader == one.writer or one.reader == (its.world.here, hand.thread):
                return Repair(why=UNKNOWN)
            verified.append(source)
        if source.weight != "LOW" or one.state == FIX:
            orders.append((source, one))
            check.append(point(source))
    if verified and not submitted(its, hand):
        return Repair(why=UNKNOWN)
    if integration:
        if len(numbers) != len(orders):
            return Repair(why=UNKNOWN)
        return _integration(its, hand, orders)
    earlier = None
    if len({one.reader for _, one in orders}) > 1:
        pair = _follow(its, hand, marks, orders)
        if not pair or len(numbers) != len(orders):
            return Repair(why=UNKNOWN)
        owner, earlier = pair
    else:
        owner = max((one for _, one in orders), key=lambda one: one.ended, default=None)
    if earlier and earlier.refused:
        verified = [source for source, _ in orders]
    evidence = [source if earlier else source[:8] for source in verified]
    proof = digest([hand.thread, hand.tip, hand.unit, hand.lead, hand.about, evidence]) if verified else ""
    return Repair(owner, "" if owner or other else CAPTAIN, tuple(check), evidence=proof, earlier=earlier)
