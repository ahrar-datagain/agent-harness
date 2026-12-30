from __future__ import annotations

import json
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Final, NamedTuple

from harness_core import (
    desk,
    kept_messages,
    neighbours,
    older,
    older_git,
    older_read,
    older_take,
    pieces,
    readings,
    review_repairs,
    threads,
    who_hears,
)
from harness_core import review_evidence as evidence
from harness_core.neighbours import Row
from harness_core.neighbours_list import digest, join
from harness_core.readings import FIX, Hand, Known, Reading
from harness_core.review_archive import Turn
from harness_core.review_repairs import Key, Marks, Source

DUE: Final = """over = 0 AND began = 0 AND due <= ? AND json_valid(about)
    AND json_type(about,'$.integration') IS NULL
    AND json_type(about,'$.piece.mends') = 'object'
    AND (SELECT sum(CASE WHEN type='array' THEN json_array_length(value) ELSE 0 END) FROM json_each(about,'$.piece.mends')) >= 2"""


class Report(NamedTuple):
    number: str
    path: str
    line: int
    weight: str
    what: str
    reading: str
    day: str
    stamp: str


def _reports(one: Reading, turn: Turn, folder: str, wanted: set[str], collected: Row, first: float, until: float) -> list[Report]:
    section = pieces.below(pieces.prose(turn.answer), readings.OLDER)
    rows, rest, wrong = pieces.findings(section)
    reports: list[Report] = []
    turn_stamp = digest(turn)
    for row in rows:
        link = evidence.TARGET.search(row)
        if not link:
            continue
        label, start, end, target = link.groups()
        bare = row.replace(link[0], f"{label}:{start}")
        item = next(iter(older_read.entries(f"- {bare}", False, set(), [], out=False)), None)
        if not item or (number := older.number("", label, int(start), item.what[:3000])) not in wanted:
            continue
        path = evidence.relative(target, (turn.root, turn.folder, folder))
        stamp = collected.get(older_take.report_key(number, one.reader, item.base))
        if (
            wrong
            or rest
            or not item.base
            or not one.base.startswith(item.base)
            or not item.day
            or item.came
            or row.count("](") != 1
            or f"Where: {link[0]}" not in row
            or not path
            or PurePosixPath(path).name != label
            or (end and int(end) < int(start))
            or (item.path, item.line) != (label, int(start))
            or not stamp
            or not first <= stamp < until
        ):
            raise ValueError("unverified earlier report")
        reports.append(Report(number, path, item.line, item.weight, item.what, one.id, item.day, digest([stamp, item, turn_stamp])))
    return reports


def answer(state: Path, ask: Row) -> Row:
    orders = {key: Reading(*row) for key, (row, _, _, _) in ask["older"].items()}
    wanted = set(ask["wanted"])
    names = {one.reader[1] for one in orders.values()}
    assigned = evidence.assignments(state, names, local=True)
    projects = {p for p, repo in evidence.projects_here(state) if repo == ask["repo"]}
    collected = older.kept(state, "read")["read"].get("said", {})
    by_thread: defaultdict[str, list[Turn]] = defaultdict(list)
    for row in evidence.returned(names):
        turn = Turn(*row)
        by_thread[turn.thread].append(turn)
    expected: defaultdict[str, list[str]] = defaultdict(list)
    for one in sorted(orders.values(), key=lambda o: o.began):
        expected[one.reader[1]].append(one.id)
    matches: list[Report] = []
    for thread, turns in by_thread.items():
        first = readings.seconds(turns[0].ended)
        until = readings.seconds(turns[1].started) if len(turns) > 1 else time.time()
        found = [
            _reports(orders[key], t, ask["older"][key][1], wanted, collected, first, until)
            if t.answer and t.prompt and (key := readings.marked(t.prompt)) in orders
            else []
            for t in turns
        ]
        if not any(found):
            continue
        if (
            not all(found)
            or len({frozenset(report.number for report in group) for group in found}) != 1
            or [readings.marked(t.prompt) for t in turns] != expected[thread]
            or thread != readings.OURS + expected[thread][0]
        ):
            return {}
        lead, called, since = assigned[thread]
        for ordinal, (t, reports) in enumerate(zip(turns, found, strict=True), 1):
            one = orders[readings.marked(t.prompt)]
            _, _, findings, issued = ask["older"][one.id]
            prompt = t.prompt.partition("\n\nYou begin anew with this:")[0]
            order = evidence.Order(thread, one.tip, one.base, one.state, one.began, one.ticket, one.unit, t.project, findings)
            final, user, run = json.loads(t.final), json.loads(t.user), json.loads(t.details)
            if (
                one.reader[0] != ask["machine"]
                or one.repo != ask["repo"]
                or t.ordinal != ordinal
                or t.status != "completed"
                or not t.bound(one)
                or readings.seconds(t.started) != one.began
                or not one.began <= readings.seconds(t.ended) <= one.ended
                or (user["createdBy"], user["creationSource"]) != ("user", "mcp")
                or (final["threadId"], final["runId"], final["id"], final["role"], final["streaming"]) != (thread, t.run, t.message, "assistant", False)
                or any("ContinuationOfRunId" in k for k in run)
                or {x["id"]: x["value"] for x in run["modelSelection"].get("options", ())} != one.target.get("options", {})
                or projects != {t.project}
                or one.target.get("projectId", t.project) != t.project
                or not 0 < since <= one.began
                or lead != join(one.writer)
                or digest([lead, called, threads.one_line(t.title, 80), prompt]) != issued
                or not evidence.marked(prompt, one.id, order)
                or not evidence.agrees(order, one.id, t.answer)
            ):
                return {}
            if ordinal > 1:
                previous = turns[ordinal - 2]
                old_order, _, old_answer = t.prompt.partition("\n## Your first order\n")[2].partition("\n## Your last answer\n")
                if old_order.strip() != readings.told_of(turns[0].prompt) or not old_answer.strip().startswith(readings.told_of(previous.answer)):
                    return {}
            matches.extend(report._replace(stamp=digest([report.stamp, assigned[thread]])) for report in reports)
    return {"request": digest(ask), "reports": matches, "bound": digest([ask, matches])}


def _prompt(one: Reading, piece: readings.Piece, last: Reading | None, called: str) -> str:
    step = readings.Step("", before=last if last and last.reader == one.reader else None, last=last, had=tuple(piece.unread))
    text = readings.task(one.id, one.unit, piece, step, called)
    head, rules = text.rsplit("\n\nRead only: ", 1)
    if not step.before:
        head = head.replace(f"{one.unit}.", f"{one.unit}. You belong to another provider than its writer.", 1)
    unread = readings.not_read(piece, step)
    if last and last.state == FIX and unread:
        head = head.replace(
            readings.REPAIR_SCOPE + "\n" + unread,
            unread
            + " What repairs an earlier point in them belongs to 1 and 2. All else in them is new work and no repair: read it in full, look for faults in it, and assume that there are some until you have looked. In all the rest: No new hunt. What you see besides counts only if it may stop the piece.",
        )
    return head + "\n\nRead only: " + rules.replace("or show somebody what", "or show a client what", 1).replace(readings.FOR_PEOPLE + "\n", "", 1)


def _authority(its: Known, one: Reading, raw: Key, changes: list[desk.Assignment], said: float) -> bool:
    world = its.world
    lead = world.led.get(one.writer)
    if not lead or not 0 < world.noted.get(one.writer, 0) <= one.handed or who_hears.leads(world, one.writer) != one.lead:
        return False
    original = lead
    since = world.noted[one.writer]
    for change in changes:
        if change.previous != lead or change.when <= since or one.handed <= change.when <= one.ended or change.when >= said:
            return False
        lead, since = change.lead, change.when
        if change.when < one.handed:
            original = lead
    return (original, lead) == (raw, one.lead) and not its.stopped(raw, one.unit) and not its.stopped(lead, one.unit)


class Job(NamedTuple):
    hand: Hand
    board: list[older.Open]

    @property
    def key(self) -> Key:
        return self.hand.thread, self.hand.tip


class Origin(NamedTuple):
    project: str
    folder: str
    assigned: float
    stamp: str


def _orders(state: Path, world: desk.World, jobs: list[Job], paths: set[str]) -> tuple[dict[str, Reading], Row, dict[str, Origin], set[Key]]:
    repo = jobs[0].hand.about["piece"]["repo"]
    rows, raw = evidence.historical_orders(state, {repo}, world.at - readings.KEPT_S, None)
    scope = {(h.about["project"], h.lead) for h, _ in jobs}
    fields_by_id = {key: json.loads(text) for key, text in raw.items()}
    related = {(row[1], row[16]) for row in rows if (around := fields_by_id[row[0]].get("around")) and not paths.isdisjoint(around[0][1])}
    rows = [row for row in rows if (row[1], row[16]) in related]
    its = readings.known(state, world, world.at, [row[4] for row in rows])
    counts = Counter(one.id for one in its.readings)
    titles = evidence.writer_projects({*(h.thread for h, _ in jobs), *(row[1] for row in rows)}, time.monotonic() + 1)
    offered = evidence.projects_here(state)
    called = neighbours.name_here(state)
    peers = kept_messages.places(state)
    authors = {
        j.key
        for j in jobs
        if (j.hand.about["project"], repo) in offered and titles.get((j.hand.thread, j.hand.about["project"], j.hand.about["piece"]["folder"]))
    }
    bindings: dict[str, Origin] = {}
    changes: defaultdict[Key, list[desk.Assignment]] = defaultdict(list)
    for change in sorted(world.words):
        changes[change.writer].append(change)
    seen: dict[Key, Reading] = {}
    orders: dict[str, Reading] = {}
    issued: Row = {}
    for row in sorted(rows, key=lambda x: x[17]):
        key, writer, _, base, tip, vote, reader, began, ended, target, found, place, ticket, at, said, lead, unit, when, folder, form = row
        one = its.of(tip)
        if not one or one.id != key or (place, one.lead) not in scope or ticket or form or counts[key] != 1 or one.replacement:
            continue
        before = seen.get((writer, unit))
        seen[writer, unit] = one
        host, name = one.reader
        original = neighbours.address(lead)
        if (
            not called
            or host != world.here
            and (host not in peers or host in world.unread or world.at - world.listed.get(host, 0) >= neighbours.SILENT_S)
            or not name.startswith(readings.OURS)
            or one.target.get("environmentId", host) != host
            or one.writer[0] != world.here
            or one.repo != repo
            or one.reader in (one.writer, original, one.lead)
            or any(world.now(x) != x or x in world.moving for x in (one.writer, one.reader, original, one.lead))
            or (writer, base, tip, vote, reader, began, ended, unit, at, when)
            != (one.writer[1], one.base, one.tip, one.state, join(one.reader), one.began, one.ended, one.unit, one.handed, one.when)
            or not at <= said <= when <= began <= ended < world.at
            or json.loads(target) != one.target
            or json.loads(found) != one.found
            or not _authority(its, one, original, changes[one.writer], world.at)
            or not evidence.rooted(folder)
            or not (title := titles.get((writer, place, folder)))
        ):
            continue
        fields = fields_by_id[key]
        if "mends" in fields or fields["folder"] != folder:
            continue
        piece = readings.Piece(**(fields | {"folder": Path(folder)}))
        prior = before if before and before.tip in piece.older else None
        if prior and prior.ended >= said:
            continue
        local = "" if host == world.here else called
        prompt = _prompt(one, piece, prior, local)
        orders[key] = one
        issued[key] = (one._replace(found=[], why=""), folder, digest(one.found), digest([join(one.writer), local, title, prompt]))
        stamp = digest([row, fields, changes[one.writer], world.noted[one.writer], issued[key]])
        bindings[key] = Origin(place, folder, changes[one.writer][-1].when if changes[one.writer] else world.noted[one.writer], stamp)
    return orders, issued, bindings, authors


class Proof(NamedTuple):
    independent: set[Key]
    points: tuple[str, ...]
    stamp: str
    reports: tuple[Report, ...]


def _check(
    job: Job, files: Mapping[str, list[str]], orders: Mapping[str, Reading], by_number: Mapping[str, list[Report]], bindings: Mapping[str, Origin]
) -> Proof | None:
    hand, board = job
    piece = hand.about["piece"]
    reports: list[Report] = []
    commits = {number: oid for oid, names in piece["mends"].items() for number in names}
    if not commits.keys() <= by_number.keys():
        return None
    points: list[str] = []
    for item in board:
        family = set[tuple[Key, str, str, str]]()
        for number in item.numbers:
            entries = by_number[number]
            first = entries[0]
            if (
                PurePosixPath(first.path).name != item.path
                or first.weight != item.weight
                or first.path not in files[commits[number]]
                or number == item.id
                and (first.line, older.cut(first.what, 120)) != (item.line, item.what)
                or len({o.reading for o in entries}) != len(entries)
                or len({(o.path, o.line, o.what, o.weight, orders[o.reading].reader, orders[o.reading].base) for o in entries}) != 1
            ):
                return None
            for report in entries:
                one = orders[report.reading]
                origin = bindings[report.reading]
                if (
                    one.lead != hand.lead
                    or one.reader == (one.writer[0], hand.thread)
                    or max(one.ended, origin.assigned) >= hand.about["said"]
                    or origin.project != hand.about["project"]
                ):
                    return None
                family.add((one.writer, one.unit, origin.folder, report.path))
                reports.append(report)
                points.append(
                    readings.told_of(
                        f"{report.weight} {number} from {one.id} on {one.base}..{one.tip}: {report.path}:{report.line} {report.what}. When: {report.day}"
                    )
                )
        if len(family) != 1:
            return None
    proof = digest([hand.thread, hand.unit, hand.lead, hand.tip, hand.at, hand.about, board, sorted((r, bindings[r.reading]) for r in reports)])
    return Proof({(piece["repo"], n) for n in commits}, tuple(points), proof, tuple(reports))


def _batch(state: Path, world: desk.World, jobs: list[Job], previous: Mapping[Key, Proof], there: Callable[[str, Row], Row] | None) -> dict[Key, Proof]:
    repo = jobs[0].hand.about["piece"]["repo"]
    folder = Path(jobs[0].hand.about["piece"]["folder"])
    marks = review_repairs.from_commits(folder, repo, [job.hand for job in jobs])
    jobs = [job for job in jobs if marks.get(job.key) == job.hand.about["piece"]["mends"]]
    if not jobs:
        return {}
    files = older_git.files_of(folder, {oid for job in jobs for oid in marks[job.key]})
    wanted = sorted({n for job in jobs for item in job.board for n in item.numbers})
    labels = {item.path for job in jobs for item in job.board}
    paths = {name for names in files.values() for name in names if PurePosixPath(name).name in labels}
    if not paths:
        return {}
    orders, issued, bindings, authors = _orders(state, world, jobs, paths)
    by_number: defaultdict[str, list[Report]] = defaultdict(list)
    if there:
        by_host: defaultdict[str, Row] = defaultdict(dict)
        for key, one in orders.items():
            by_host[one.reader[0]][key] = issued[key]
        for host, batch in sorted(by_host.items()):
            request: Row = {"machine": host, "repo": repo, "older": batch, "wanted": wanted}
            reply = there(host, {"do": "reader-stands", "readers": [], "evidence": request}).get("evidence", {})
            if reply.get("request") != digest(request) or reply.get("bound") != digest([request, reply["reports"]]):
                return {}
            for row in reply["reports"]:
                report = Report(*row)
                if report.reading not in batch or not report.stamp:
                    return {}
                by_number[report.number].append(report)
    else:
        saved = {report for job in jobs for report in previous[job.key].reports}
        for report in sorted(saved, key=lambda x: orders[x.reading].began):
            by_number[report.number].append(report)
    result: dict[Key, Proof] = {}
    for job in jobs:
        if job.key in authors and (proof := _check(job, files, orders, by_number, bindings)) and (there or previous.get(job.key) == proof):
            result[job.key] = proof
    return result


def proofs(
    state: Path,
    its: Known,
    hands: Collection[Hand],
    marks: Mapping[Key, Marks],
    links: Mapping[Key, list[Source]],
    independent: set[Key],
    previous: Mapping[Key, Proof],
    there: Callable[[str, Row], Row] | None = None,
) -> dict[Key, Proof]:
    if its.world.trouble:
        return {}
    opened = older.open_(state, its.world)
    counts = Counter(n for item in opened for n in item.numbers)
    groups = {
        item.id: item
        for item in opened
        if item.ids and not item.repo and not item.place and item.ticket and item.path and item.line and all(counts[n] == 1 for n in item.numbers)
    }
    batch: defaultdict[str, list[Job]] = defaultdict(list)
    for hand in hands:
        key = hand.thread, hand.tip
        piece = hand.about["piece"]
        if not there and key not in previous:
            continue
        numbers = [n for names in marks.get(key, {}).values() for n in names]
        board = [groups[n] for n in sorted(numbers) if n in groups]
        if (
            not board
            or hand.over
            or hand.began
            or "integration" in hand.about
            or not hand.about.get("project")
            or not piece.get("mends")
            or piece["mends"] != marks[key]
            or piece["tip"] != hand.tip
            or hand.tip in its.successors
            or any(item.ticket != hand.about.get("ticket") for item in board)
            or sorted(numbers) != sorted(n for item in board for n in item.numbers)
            or any((piece["repo"], n) in links or (piece["repo"], n) in independent for n in numbers)
            or its.stopped(hand.lead, hand.unit)
            or not review_repairs.submitted(its, hand)
            or its.world.newest[(its.world.here, hand.thread), hand.unit].ticket != hand.about["ticket"]
        ):
            continue
        batch[piece["repo"]].append(Job(hand, board))
    result: dict[Key, Proof] = {}
    for jobs in batch.values():
        with suppress(*readings.broken()):
            result.update(_batch(state, its.world, jobs, previous, there))
    return result


def prepare(state: Path, here: str, now: float, hands: Collection[Hand], there: Callable[[str, Row], Row]) -> dict[Key, Proof]:
    def eligible(hand: Hand) -> bool:
        with suppress(*readings.broken(), AttributeError):
            fields = hand.about["piece"]
            given: Marks = fields["mends"]
            return bool(
                "integration" not in hand.about
                and evidence.rooted(fields["folder"])
                and fields["tip"] == hand.tip
                and isinstance(fields["older"], list)
                and all(type(x) is str for x in fields["older"])
                and type(given) is dict
                and all(type(group) is list and all(type(n) is str for n in group) for group in given.values())
            )
        return False

    hands = [h for h in hands if eligible(h)]
    if not hands:
        return {}
    marks = review_repairs.requests(state, hands)
    its = readings.known(state, desk.world(state, here), now, [h.tip for h in hands])
    links, _ = review_repairs.sources(state, hands, marks)
    return proofs(state, its, hands, marks, links, review_repairs.separate(state, its), {}, there)
