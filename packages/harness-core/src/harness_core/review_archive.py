from __future__ import annotations

import json
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple

from harness_core import desk, kept_messages, neighbours, older, older_read, pieces, readings, threads
from harness_core import review_evidence as evidence
from harness_core.neighbours import Row
from harness_core.neighbours_list import digest, join
from harness_core.readings import GO, Hand, Known, Reading
from harness_core.review_repairs import Key, Marks, Source


def _identity(one: Reading) -> str:
    origin = one.id, one.writer, one.lead, one.repo, one.ticket, one.unit
    return digest([origin, one.reader, one.tip, one.base, one.began, one.state, one.model, one.target, one.form, one.found])


def _eligible(one: Reading) -> bool:
    return bool(
        one.state == GO
        and one.ended
        and not one.found
        and not one.form
        and one.ticket
        and one.began
        and not one.replacement
        and one.reader[1].startswith(readings.OURS)
        and one.reader[1] != readings.OURS + one.id
        and one.reader not in (one.lead, one.writer)
    )


def _original_task(one: Reading, piece: readings.Piece, previous: str, called: str) -> str:
    last = one._replace(tip=previous)
    step = readings.Step("", before=last, last=last, had=tuple(piece.unread))
    text = readings.task(one.id, one.unit, piece, step, called)
    head, rules = text.rsplit("\n\nRead only: ", 1)
    return head + "\n\nRead only: " + rules.replace("or show somebody what", "or show a client what", 1).replace(readings.FOR_PEOPLE + "\n", "", 1)


class Issued(NamedTuple):
    row: str
    prompt: str


def _orders(state: Path, its: Known, candidates: Mapping[str, Reading]) -> dict[str, Issued]:
    here = its.world.here
    repos = {one.repo for one in candidates.values()}
    if not repos or not (called := neighbours.name_here(state)):
        return {}
    rows, raw = evidence.historical_orders(state, repos, its.world.at - readings.KEPT_S, candidates)
    count = Counter(r[4] for r in rows)
    writers = {one.writer[1] for one in candidates.values()}
    titles = evidence.writer_projects(writers, time.monotonic() + 1)
    offered = evidence.projects_here(state)
    history: dict[str, tuple[str, str, float, tuple[str, ...], str]] = {}
    found: dict[str, Issued] = {}
    for row in sorted(rows, key=lambda r: r[7]):
        id_, writer, repo, base, tip, vote, reader, began, ended, target, results, project, ticket, _, said, lead, unit, _, folder, form = row
        previous = history.get(reader)
        assignment = writer, repo, project, ticket, lead, unit, folder
        history[reader] = tip, vote, ended, assignment, digest(row)
        one = candidates.get(id_)
        if not one or not previous:
            continue
        prior, verdict, completed, assigned, stamp = previous
        if (
            one.writer != (here, writer)
            or (one.repo, one.tip, one.ticket) != (repo, tip, ticket)
            or (base, vote, reader, began, ended, lead, unit) != (one.base, one.state, join(one.reader), one.began, one.ended, join(one.lead), one.unit)
            or json.loads(target) != one.target
            or json.loads(results) != one.found
            or one.target.get("environmentId", one.reader[0]) != one.reader[0]
            or verdict != GO
            or completed >= said
            or assigned != assignment
            or count[prior] != 1
            or form
            or count[tip] != 1
            or (project, repo) not in offered
            or not evidence.rooted(folder)
            or not (title := titles.get((writer, project, folder)))
        ):
            continue
        fields = json.loads(raw[id_])
        if "mends" in fields or prior not in fields["older"] or fields["folder"] != folder or not fields.get("asked"):
            continue
        piece = readings.Piece(**(fields | {"folder": Path(folder)}))
        local = one.reader[0] == here
        if not local and one.reader[0] not in its.world.readings:
            continue
        task = _original_task(one, piece, prior, "" if local else called)
        found[id_] = Issued(digest([row[:-1], stamp]), digest([_identity(one), title, project if local else "", task]))
    return found


class Turn(NamedTuple):
    thread: str
    project: str
    title: str
    root: str
    folder: str
    run: str
    ordinal: int
    status: str
    started: str
    asked: str
    prompt: str
    message: str
    answer: str
    details: str
    user: str
    final: str
    ended: str

    def bound(self, one: Reading) -> bool:
        row, user = json.loads(self.details), json.loads(self.user)
        model = row["modelSelection"]
        return bool(
            self.asked == self.run == user["runId"] == row["id"]
            and user["id"] == row["userMessageId"]
            and row["threadId"] == self.thread == user["threadId"] == one.reader[1]
            and row["ordinal"] == self.ordinal
            and row["status"] == self.status
            and row["completedAt"] == self.ended
            and not user["streaming"]
            and user["role"] == "user"
            and row["providerInstanceId"] == model["instanceId"] == one.target["providerInstanceId"]
            and model["model"] == one.target["model"]
            and one.model == f"{model['instanceId']}/{model['model']}"
        )


def _completed(one: Reading, turn: Turn, children: Mapping[str, list[Turn]]) -> Turn | None:
    user, run = json.loads(turn.user), json.loads(turn.details)
    if (
        not turn.bound(one)
        or (user["createdBy"], user["creationSource"]) != ("user", "mcp")
        or any("ContinuationOfRunId" in k for k in run)
        or readings.seconds(turn.started) != one.began
    ):
        return None
    if turn.status == "completed":
        return turn if not children.get(turn.run) else None
    if turn.status != "cancelled" or len(children.get(turn.run, ())) != 1:
        return None
    (child,) = children[turn.run]
    detail, user = json.loads(child.details), json.loads(child.user)
    if (
        child.status != "completed"
        or child.ordinal != turn.ordinal + 1
        or child.thread != turn.thread
        or child.project != turn.project
        or not child.bound(one)
        or child.run == turn.run
        or child.asked == turn.asked
        or children.get(child.run)
        or detail.get("restartContinuationOfRunId") != turn.run
        or detail.get("contextHandoffId")
        or any("ContinuationOfRunId" in k and k != "restartContinuationOfRunId" for k in detail)
        or not run.get("providerThreadId")
        or detail.get("providerThreadId") != run["providerThreadId"]
        or detail["modelSelection"] != run["modelSelection"]
        or (user["createdBy"], user["creationSource"]) != ("agent", "server")
        or user["notification"]["source"]["kind"] != "system"
        or user["notification"]["outcome"] != "updated"
        or user["notification"]["detail"] != child.prompt
        or readings.seconds(child.started) < readings.seconds(turn.ended)
    ):
        return None
    return child


def _matches(state: Path, orders: Mapping[str, Reading], issued: Mapping[str, Issued], wanted: Mapping[str, str]) -> Row:
    names = {one.reader[1] for one in orders.values()}
    if not names:
        return {}
    assigned = evidence.assignments(state, names, local=True)
    projects: defaultdict[str, set[str]] = defaultdict(set)
    for project, repo in evidence.projects_here(state):
        projects[repo].add(project)
    marked: defaultdict[str, list[Turn]] = defaultdict(list)
    children: defaultdict[str, list[Turn]] = defaultdict(list)
    for row in evidence.returned(names):
        turn = Turn(*row)
        if turn.prompt and turn.prompt.startswith("[reading "):
            marked[readings.marked(turn.prompt)].append(turn)
        for key, value in json.loads(turn.details).items():
            if key.endswith("ContinuationOfRunId") and value:
                children[value].append(turn)
    result: Row = {}
    for id_, one in orders.items():
        if id_ not in issued or len(marked[id_]) != 1:
            continue
        (turn,) = marked[id_]
        with suppress(*readings.broken()):
            lead, called, since = assigned[one.reader[1]]
            if (
                lead != join(one.writer)
                or not 0 < since <= one.began
                or projects[one.repo] != {turn.project}
                or one.target.get("projectId", turn.project) != turn.project
            ):
                continue
            finish = _completed(one, turn, children)
            if not finish or not finish.answer or not one.began <= readings.seconds(finish.ended) <= one.ended:
                continue
            final = json.loads(finish.final)
            if (final["threadId"], final["runId"], final["id"], final["role"], final["streaming"]) != (
                turn.thread,
                finish.run,
                finish.message,
                "assistant",
                False,
            ):
                continue
            local = one.writer[0] == one.reader[0]
            title = threads.one_line(turn.title, 80)
            main = turn.prompt.partition("\n\nYou begin anew with this:")[0]
            if digest([_identity(one), title, turn.project if local else "", main]) != issued[id_].prompt:
                continue
            order = evidence.Order(turn.thread, one.tip, one.base, GO, one.began, one.ticket, "", turn.project, digest(one.found))
            if not evidence.marked(turn.prompt, id_, order) or not evidence.agrees(order, id_, finish.answer):
                continue
            same_day = pieces.below(pieces.prose(finish.answer), readings.SAME_DAY)
            for item in older_read.entries(same_day, True, set(), [], out=False):
                if item.weight != "LOW" or item.piece != one.ticket or item.base and not one.tip.startswith(item.base):
                    continue
                what = item.what[:3000]
                number = older.number(title, item.piece, what)
                if wanted.get(number) != evidence.due(one.ticket, what, item.path, item.line):
                    continue
                if not item.path and finish == turn:
                    continue
                proof = digest([issued[id_], lead, called, since, turn, finish])
                result.setdefault(number, []).append([id_, proof])
    return result


def _current(world: desk.World, peer: str) -> bool:
    return peer in world.listed and peer not in world.unread and world.at - world.listed[peer] < neighbours.SILENT_S


def answer(state: Path, ask: Row) -> Row:
    here = threads.machine()
    peer = ask["archive"]["peer"]
    if not here or ask["machine"] != here or peer not in kept_messages.places(state):
        return {}
    world = desk.world(state, here)
    if world.trouble or not _current(world, peer):
        return {}
    its = readings.known(state, world, world.at)
    orders = {
        one.id: one
        for one in its.readings
        if one.writer[0] == here
        and one.reader[0] in (here, peer)
        and one.repo == ask["repo"]
        and _eligible(one)
        and ask["archive"]["orders"].get(one.id) == _identity(one)
        and its.of(one.tip) == one
        and not its.stopped(world.now(one.lead), one.unit)
        and world.now(one.writer) == one.writer
        and world.now(one.reader) == one.reader
    }
    issued = _orders(state, its, orders)
    local = {key: one for key, one in orders.items() if one.reader[0] == here}
    matches = _matches(state, local, issued, ask["wanted"])
    return {"request": digest(ask), "issued": issued, "matches": matches, "bound": digest([ask, issued, matches])}


def recover(
    state: Path, its: Known, hands: Collection[Hand], marks: Mapping[Key, Marks], links: Mapping[Key, list[Source]], there: Callable[[str, Row], Row]
) -> dict[Key, list[Source]]:
    requests: defaultdict[str, set[tuple[str, str, str, Key]]] = defaultdict(set)
    companions: list[tuple[set[Key], set[Key]]] = []
    for h in hands:
        piece = h.about["piece"]
        if h.over or piece["tip"] != h.tip or not h.about.get("ticket") or not h.about.get("project"):
            continue
        for names in marks.get((h.thread, h.tip), {}).values():
            grouped = {(piece["repo"], n) for n in names}
            existing = grouped.intersection(links)
            missing = grouped - existing
            if existing and missing:
                companions.append((missing, existing))
            for repo, n in missing:
                requests[n].add((repo, h.about["project"], h.about["ticket"], h.lead))
    if not requests:
        return {}
    world = its.world
    opened = {x.id: x for x in older.open_(state, world) if x.weight == "LOW" and not x.ids}
    board = {n: opened[n] for n in requests if n in opened and len(requests[n]) == 1}
    if not board or world.trouble:
        return {}
    offered = evidence.projects_here(state)
    wanted: defaultdict[tuple[str, str, Key], dict[str, str]] = defaultdict(dict)
    for number, item in board.items():
        ((repo, project, ticket, lead),) = requests[number]
        located = item.repo == repo and item.path and item.line > 0
        absent = not item.repo and not item.path and not item.line and not item.place
        if (located or absent) and (project, repo) in offered and ticket == item.ticket:
            wanted[repo, ticket, lead][number] = evidence.due(ticket, item.what, item.path, item.line)
    if not wanted:
        return {}
    peers = kept_messages.places(state)
    counts = Counter(one.id for one in its.readings)
    groups: defaultdict[tuple[str, str], dict[str, Reading]] = defaultdict(dict)
    targets: defaultdict[tuple[str, str], set[tuple[str, str, Key]]] = defaultdict(set)
    for one in its.readings:
        host = one.writer[0]
        need = wanted.get((one.repo, one.ticket, one.lead))
        if (
            not need
            or host == world.here
            or host not in peers
            or not _current(world, host)
            or not _eligible(one)
            or one.reader[0] not in (host, world.here)
            or counts[one.id] != 1
            or its.of(one.tip) != one
        ):
            continue
        groups[host, one.repo][one.id] = one
        targets[host, one.repo].add((one.repo, one.ticket, one.lead))
    result: defaultdict[Key, list[Source]] = defaultdict(list)
    for (host, repo), orders in groups.items():
        need = {n: stamp for batch in targets[host, repo] for n, stamp in wanted[batch].items()}
        archive = {"peer": world.here, "orders": {key: _identity(one) for key, one in orders.items()}}
        ask: Row = {"machine": host, "repo": repo, "archive": archive, "orders": {}, "wanted": need}
        response = there(host, {"do": "reader-stands", "readers": [], "evidence": ask})
        if type(response.get("evidence")) is not dict:
            return {}
        reply: Row = response["evidence"]
        if (
            reply.get("request") != digest(ask)
            or type(reply.get("issued")) is not dict
            or type(reply.get("matches")) is not dict
            or reply.get("bound") != digest([ask, reply["issued"], reply["matches"]])
            or not reply["issued"].keys() <= orders.keys()
        ):
            return {}
        issued = {k: Issued(*v) for k, v in reply["issued"].items()}
        local = {k: o for k, o in orders.items() if o.reader[0] == world.here}
        for destination, matches in [(host, reply["matches"]), (world.here, _matches(state, local, issued, need))]:
            for number, rows in matches.items():
                for key, proof in rows:
                    one = orders[key]
                    if number not in wanted[repo, one.ticket, one.lead] or one.reader[0] != destination or key not in issued or not proof:
                        return {}
                    item = board[number]
                    link = digest([_identity(one), issued[key], item, proof])
                    result[repo, number].append(Source(number, key, one.tip, join(one.writer), join(one.reader), item.weight, item.what, link))
    _verify_group(state, its, links, opened, companions, result)
    return result


def _verify_group(
    state: Path,
    its: Known,
    links: Mapping[Key, list[Source]],
    opened: Mapping[str, older.Open],
    companions: list[tuple[set[Key], set[Key]]],
    result: dict[Key, list[Source]],
) -> None:
    world = its.world
    paired = {key for missing, existing in companions if not missing.isdisjoint(result) for key in existing}
    if not paired:
        return
    by_id = {one.id: one for one in its.readings}
    required = {
        number: src.reading
        for repo, number in paired
        for src in links[repo, number]
        if src.weight == "LOW" and src.evidence and neighbours.address(src.reader)[0] == world.here
    }
    if not required:
        return
    same = {key: by_id[key] for key in required.values() if key in by_id and _eligible(by_id[key])}
    expected = {n: evidence.due(x.ticket, x.what, x.path, x.line) for n in required if (x := opened.get(n))}
    confirmed = _matches(state, same, _orders(state, its, same), expected)
    rejected = {n for n, expected_id in required.items() if [x[0] for x in confirmed.get(n, ())] != [expected_id]}
    for missing, existing in companions:
        if any(n in rejected for _, n in existing):
            for key in missing:
                result.pop(key, None)
            continue
        related = digest(sorted((n, confirmed[n]) for _, n in existing if n in required))
        for key in sorted(missing.intersection(result)):
            result[key] = [src._replace(evidence=digest([src.evidence, related])) for src in result[key]]
