from __future__ import annotations

import json
import re
import shlex
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping
from pathlib import Path, PurePosixPath
from typing import Final, NamedTuple

from harness_core import desk, migration_view, neighbours, older, older_read, pieces, readings, t3_runs, threads, who_hears
from harness_core.neighbours import Row
from harness_core.neighbours_list import digest
from harness_core.review_repairs import Key, Marks, Source

_T: Final = "orchestration_v2_projection_threads"
_R: Final = "orchestration_v2_projection_runs"
_M: Final = "orchestration_v2_projection_messages"
_P: Final = "projection_projects"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _T: dict.fromkeys(("thread_id", "project_id", "deleted_at", "payload_json"), "TEXT"),
    _P: dict.fromkeys(("project_id", "title", "deleted_at", "workspace_root"), "TEXT"),
    _R: dict.fromkeys(("thread_id", "run_id", "payload_json", "status", "completed_at"), "TEXT") | {"ordinal": "INTEGER"},
    _M: dict.fromkeys(("thread_id", "run_id", "message_id", "role", "created_at", "payload_json"), "TEXT") | {"streaming": "INTEGER"},
}
_INDEXES: Final = {
    _R + "_thread_ordinal_idx": ("thread_id", "ordinal"),
    _M + "_thread_created_idx": ("thread_id", "created_at", "message_id"),
}
_FINAL: Final = f"""
    SELECT t.thread_id, p.project_id, p.title, p.workspace_root, json_extract(t.payload_json, '$.worktreePath'),
           r.run_id, r.ordinal, r.status, json_extract(r.payload_json, '$.startedAt'),
           json_extract(m.payload_json, '$.text'), a.message_id, CASE WHEN NOT a.streaming THEN json_extract(a.payload_json, '$.text') END
      FROM json_each(?) k CROSS JOIN {_T} t ON t.thread_id = k.value
      JOIN {_P} p ON p.project_id = t.project_id AND p.deleted_at IS NULL
      CROSS JOIN {_R} r INDEXED BY {_R}_thread_ordinal_idx ON r.thread_id = t.thread_id
      LEFT JOIN {_M} m ON m.message_id = json_extract(r.payload_json, '$.userMessageId') AND m.thread_id = t.thread_id AND m.role = 'user'
      LEFT JOIN {_M} a ON a.message_id = (
          SELECT x.message_id FROM {_M} x INDEXED BY {_M}_thread_created_idx
           WHERE x.thread_id = t.thread_id AND x.created_at BETWEEN m.created_at AND r.completed_at
             AND x.run_id = r.run_id AND x.role = 'assistant' ORDER BY x.created_at DESC, x.message_id DESC LIMIT 1)
     WHERE t.deleted_at IS NULL ORDER BY t.thread_id, r.ordinal
"""


class Order(NamedTuple):
    thread: str
    tip: str
    base: str
    state: str
    began: float
    ticket: str
    unit: str
    project: str
    findings: str


def _marked(prompt: str, id_: str, order: Order) -> bool:
    main = prompt.partition("\n## Your first order")[0].partition("\n## Previous review")[0]
    commit = re.search(r"(?m)^The commit: ([a-f0-9]+)\. What is new: ", main)
    whole = re.search(r"The whole piece: ([a-f0-9]+)\.\.([a-f0-9]+)", main)
    return bool(
        prompt.startswith(readings.mark(id_) + " ")
        and commit
        and commit[1] == order.tip
        and (not whole or order.base.startswith(whole[1]) and order.tip.startswith(whole[2]))
        and f"VERDICT {id_} FIX {order.tip}" in main.splitlines()
    )


def _entry(weight: str, what: str, path: str, line: int) -> str:
    return digest([weight, threads.one_line(older.cut(what, 120)), path, line])


def recorded(found: list[str], expected: str) -> bool:
    if digest(found) == expected:
        return True
    historical = [f"{level} {threads.one_line(body, 200)}" for level, _, body in (line.partition(" ") for line in found)]
    return digest(historical) == expected


def agrees(order: Order, id_: str, answer: str) -> bool:
    votes = re.findall(r"VERDICT ([a-f0-9]{8}) (GO|FIX) ([a-f0-9]{40,64})", answer.replace("*", "").replace("`", ""))
    if votes != [(id_, order.state.upper(), order.tip)]:
        return False
    verdict = readings.verdict(answer, id_, order.tip, complete=True)
    return verdict.state == order.state and recorded(verdict.found, order.findings)


def _root(path: str) -> bool:
    if not path:
        return False
    root = PurePosixPath(path)
    return root.anchor == "/" and path != "/" and ".." not in root.parts and str(root) == path


def _local(prompt: str, tip: str, folder: str) -> str:
    if not _root(folder):
        return ""
    quoted = shlex.quote(folder)
    lines = [line for line in prompt.partition("\nTHE WRITER CLAIMS")[0].splitlines() if line.startswith("It lies ")]
    if len(lines) == 1 and lines[0].startswith(f"It lies in the folder {quoted}. ") and lines[0].endswith(f"git -C {quoted} show {tip}:<path>"):
        return folder
    return ""


def relative(path: str, roots: Collection[str]) -> str | None:
    if not path:
        return path
    file = PurePosixPath(path)
    if ".." in file.parts or str(file) != path:
        return None
    if not file.is_absolute():
        return path
    paths = {str(file.relative_to(root)) for root in roots if _root(root) and file.is_relative_to(root) and file != PurePosixPath(root)}
    return paths.pop() if len(paths) == 1 else None


def _matches(order: Order, project: str, answer: str, wanted: Mapping[str, str], roots: Collection[str] = ()) -> list[str]:
    clean = pieces.prose(answer)
    found: list[str] = []
    for section in (readings.OLDER, readings.SAME_DAY, readings.TOO_MUCH):
        due = section != readings.OLDER
        for item in older_read.entries(pieces.below(clean, section), due, set(), [], out=section == readings.TOO_MUCH):
            if item.base and not (order.tip if due else order.base).startswith(item.base):
                continue
            what = item.what[:3000]
            if due:
                if not project or item.piece and order.ticket and item.piece != order.ticket:
                    continue
                number = older.number(project, item.piece or order.ticket or order.unit, what)
            else:
                number = older.number("", item.path, item.line, what)
            path = relative(item.path, roots)
            if path is not None and number in wanted and _entry(item.weight, what, path, item.line) == wanted[number]:
                found.append(number)
    return found


def answered(ask: Row) -> Row:
    if ask["machine"] != threads.machine():
        return {}
    orders = {id_: Order(*row) for id_, row in ask["orders"].items()}
    names = {one.thread for one in orders.values() if one.thread.startswith(readings.OURS)}
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=("json_extract",)) as db:
        rows = db.execute(_FINAL, (json.dumps(sorted(names)),)).fetchall()
    seen: set[str] = set()
    found: Row = {}
    records: Row = {}
    last = local = ""
    for name, project, title, root, checkout, run, ordinal, status, start, prompt, message, answer in rows:
        prompt = prompt or ""
        again = prompt.startswith(who_hears.OURS) and prompt.endswith("Write it again in its form, under the same heading.")
        id_ = last if again else readings.marked(prompt) if prompt.startswith("[reading ") else ""
        last = ""
        if id_ not in orders or (order := orders[id_]).thread != name:
            if ask.get("history") and prompt.startswith("[reading ") and status == "completed":
                return {}
            continue
        if not again:
            if id_ in seen:
                found[id_] = []
                records.pop(id_, None)
                continue
            seen.add(id_)
            if readings.seconds(start) != order.began or not _marked(prompt, id_, order):
                continue
            issuer, folder = ask.get("folders", {}).get(id_, ("", ""))
            local = _local(prompt, order.tip, folder) if issuer == project else ""
        previous = found.pop(id_, [])
        if status != "completed" or not answer or order.project and order.project != project:
            continue
        last = id_
        if ask.get("history"):
            records.setdefault(id_, []).append([run, prompt, answer])
        if not agrees(order, id_, answer):
            continue
        matches = _matches(order, threads.one_line(title, 80), answer, ask["wanted"], (root, checkout, local))
        stamp = digest([project, root, checkout, local, run, ordinal, prompt, message, answer, previous])
        found[id_] = [[number, stamp] for number in matches]
    if ask.get("history"):
        return {"request": digest(ask), "records": {key: records[key] for key in found if key in records}, "last": last}
    return {"request": digest(ask), "matches": {key: value for key, value in found.items() if value}}


_ORDERS: Final = """
    SELECT r.id, r.thread, r.repo, r.base, r.tip, r.state, r.reader, r.began, r.ended, r.target, r.found,
           h.about ->> '$.project', h.about ->> '$.ticket', h.at, h.about ->> '$.said', h.lead, h.unit, r.at, h.about ->> '$.piece.folder'
      FROM json_each(?) k CROSS JOIN readings r ON r.repo = k.value AND r.at >= ?2 AND r.state IN ('go','fix')
      JOIN reading_hands h ON h.thread = r.thread AND h.tip = r.tip AND h.unit = r.unit AND h.lead = r.lead
     WHERE json_valid(h.about) AND h.about ->> '$.piece.repo' = r.repo AND h.about ->> '$.piece.tip' = r.tip
       AND h.about ->> '$.piece.base' = r.base AND h.at > 0 AND h.at <= h.about ->> '$.said'
       AND h.about ->> '$.said' <= r.at AND r.at <= r.ended AND r.began > 0 AND NOT r.halted
       AND length(r.base) IN (40,64) AND length(r.tip) IN (40,64) AND r.thread <> ''
"""


def recover(
    state: Path,
    world: desk.World,
    hands: Collection[readings.Hand],
    marks: Mapping[Key, Marks],
    links: Mapping[Key, list[Source]],
    there: Callable[[str, Row], Row],
) -> dict[Key, list[Source]]:
    requested: defaultdict[Key, set[str]] = defaultdict(set)
    for hand in hands:
        if hand.over or not hand.about.get("project") or hand.about["piece"]["tip"] != hand.tip:
            continue
        for names in marks.get((hand.thread, hand.tip), {}).values():
            for number in names:
                key = hand.about["piece"]["repo"], number
                if key not in links or len(links[key]) == 1 and links[key][0].writer != hand.thread:
                    requested[key].add(hand.about.get("project", ""))
    if not requested:
        return {}
    numbers = Counter(number for _, number in requested)
    opened = [one for one in older.open_(state, world) if one.id in numbers]
    board = {
        one.id: one
        for one in opened
        if (one.repo and (one.repo, one.id) in requested or not one.repo and not one.place) and one.path and one.line and one.ticket and not one.ids
    }
    wanted = {number: _entry(one.weight, one.what, one.path, one.line) for number, one in board.items() if numbers[number] == 1}
    repos = {repo for repo, number in requested if number in wanted}
    if not repos:
        return {}
    projects = {(repo, project) for (repo, number), values in requested.items() if number in wanted for project in values}
    with migration_view.opened(readings.store(state)) as db:
        if db is None:
            return {}
        rows = db.execute(_ORDERS, (json.dumps(sorted(repos)), world.at - readings.KEPT_S)).fetchall()
    by: defaultdict[Key, dict[str, Order]] = defaultdict(dict)
    originals: Row = {}
    folders: Row = {}
    for row in rows:
        id_, writer, repo, base, tip, vote, reader, began, _, raw, found, project, ticket, _, _, _, unit, _, folder = row
        if (repo, project) not in projects:
            continue
        machine, thread = neighbours.address(reader)
        target = json.loads(raw)
        if not machine or not thread.startswith(readings.OURS) or not target or target.get("environmentId", machine) != machine:
            continue
        by[machine, repo][id_] = Order(thread, tip, base, vote, began, ticket, "" if ticket else unit, target.get("projectId", ""), digest(json.loads(found)))
        if machine == world.here and folder:
            folders[id_] = (project, folder)
        originals[id_] = repo, writer, reader, tip, project, digest(row)
    result: defaultdict[Key, list[Source]] = defaultdict(list)
    for (machine, scope), orders in by.items():
        needed = {number: mark for number, mark in wanted.items() if (scope, number) in requested}
        request = {"machine": machine, "repo": scope, "orders": orders, "wanted": needed}
        if machine == world.here:
            request["folders"] = {key: folders[key] for key in orders if key in folders}
        proof = there(machine, {"do": "reader-stands", "readers": [], "evidence": request}).get("evidence", {})
        if proof.get("request") != digest(request):
            return {}
        for id_, answers in proof["matches"].items():
            if id_ not in orders:
                return {}
            repo, writer, reader, tip, project, stamp = originals[id_]
            for number, reply in answers:
                if number not in needed or not reply or requested.get((repo, number)) != {project}:
                    return {}
                one = board[number]
                what = f"{one.path}:{one.line} {one.what}"
                existing = links.get((repo, number))
                source = Source(number, id_, tip, writer, reader, one.weight, what)
                if existing and existing[0]._replace(what=what) != source:
                    return {}
                result[repo, number].append((existing[0] if existing else source)._replace(evidence=digest([stamp, reply, one])))
    return result


def history(state: Path, old: readings.Reading, hand: readings.Hand, now: float, there: Callable[[str, Row], Row]) -> str:
    machine, thread = old.reader
    sql = _ORDERS + " AND r.reader = ?3 ORDER BY r.at, r.id"
    with migration_view.opened(readings.store(state)) as db:
        if not db:
            return ""
        rows = db.execute(sql, (json.dumps([old.repo]), now - readings.KEPT_S, "\t".join(old.reader))).fetchall()
    orders: dict[str, Order] = {}
    for row in rows:
        id_, writer, repo, base, tip, vote, reader, began, ended, raw, found, project, ticket, _, _, lead, unit, _, _ = row
        if (
            project != hand.about.get("project")
            or not project
            or ended > hand.about["said"]
            or json.loads(raw).get("environmentId", machine) != machine
            or id_ == old.id
            and (writer, repo, base, tip, vote, unit, lead) != (old.writer[1], old.repo, old.base, old.tip, old.state, old.unit, "\t".join(old.lead))
        ):
            return ""
        orders[id_] = Order(thread, tip, base, vote, began, ticket, unit, json.loads(raw).get("projectId", ""), digest(json.loads(found)))
    if old.id not in orders or thread.removeprefix(readings.OURS) not in orders:
        return ""
    request = {"machine": machine, "repo": old.repo, "orders": orders, "wanted": {}, "history": True}
    reply = there(machine, {"do": "reader-stands", "readers": [], "evidence": request}).get("evidence", {})
    if reply.get("request") != digest(request) or reply["records"].keys() != orders.keys() or reply["last"] != rows[-1][0]:
        return ""
    recorded: list[str] = []
    for row in rows:
        id_, writer, repo, base, tip, vote, reader = row[:7]
        recorded.append(f"Reading {id_} by {reader} for {writer}, {vote.upper()} on {base}..{tip}")
        for _, prompt, answer in reply["records"][id_]:
            recorded.extend((readings.told_of(prompt), readings.told_of(answer)))
    return "\n\n".join(recorded)
