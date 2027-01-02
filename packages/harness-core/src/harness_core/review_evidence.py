from __future__ import annotations

import json
import re
import shlex
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Any, Final, NamedTuple

from harness_core import (
    desk,
    kept_messages,
    migration_view,
    neighbours,
    neighbours_identity,
    older,
    older_read,
    pieces,
    reading_order,
    readings,
    t3_runs,
    threads,
    who_hears,
)
from harness_core.neighbours import Row
from harness_core.neighbours_list import digest, join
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
_TURN: Final = f"""
    SELECT t.thread_id, p.project_id, p.title, p.workspace_root, json_extract(t.payload_json, '$.worktreePath'),
           r.run_id, r.ordinal, r.status, json_extract(r.payload_json, '$.startedAt'),
           m.run_id, json_extract(m.payload_json, '$.text'), a.message_id, CASE WHEN NOT a.streaming THEN json_extract(a.payload_json, '$.text') END
      {{detail}}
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


_FINAL: Final = _TURN.format(detail="")
RETURNED: Final = _TURN.format(detail=", r.payload_json, m.payload_json, a.payload_json, r.completed_at")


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


def returned(names: set[str]) -> list[tuple[Any, ...]]:
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=("json_extract",)) as db, t3_runs.deadline(db, time.monotonic() + 1):
        return db.execute(RETURNED, (json.dumps(sorted(names)),)).fetchall()


def marked(prompt: str, id_: str, order: Order) -> bool:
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


def due(ticket: str, what: str, path: str, line: int) -> str:
    return digest([ticket, _entry("LOW", what, path, line)])


def recorded(found: list[str], expected: str) -> bool:
    if digest(found) == expected:
        return True
    historical = [f"{level} {threads.one_line(body, 200)}" for level, _, body in (line.partition(" ") for line in found)]
    return digest(historical) == expected


def agrees(order: Order, id_: str, answer: str, form: str = "") -> bool:
    votes = re.findall(r"VERDICT ([a-f0-9]{8}) (GO|FIX) ([a-f0-9]{40,64})", answer.replace("*", "").replace("`", ""))
    if votes != [(id_, order.state.upper(), order.tip)]:
        return False
    verdict = readings.verdict(answer, id_, order.tip, form, complete=True, base=order.base)
    return verdict.state == order.state and recorded(verdict.found, order.findings)


def rooted(path: object) -> bool:
    if not isinstance(path, str) or not path or not path.isprintable():
        return False
    root = PurePosixPath(path)
    return root.anchor == "/" and path != "/" and ".." not in root.parts and str(root) == path


def _local(prompt: str, tip: str, folder: str) -> str:
    if not rooted(folder):
        return ""
    quoted = shlex.quote(folder)
    lines = [line for line in prompt.partition("\nTHE WRITER CLAIMS")[0].splitlines() if line.startswith("It lies ")]
    if len(lines) == 1 and lines[0].startswith(f"It lies in the folder {quoted}. ") and lines[0].endswith(f"git -C {quoted} show {tip}:<path>"):
        return folder
    return ""


def project_scopes(state: Path) -> dict[Key, Row]:
    try:
        with neighbours.opened(state, 0.2) as db:
            offer: Row = neighbours_identity.kept(db, "offer").get("offer", {}) if db else {}
    except neighbours.broken():
        return {}
    return {(p["id"], repo): offer["members"][p["id"]] for p in offer.get("said", {}).get("projects", ()) for repo in p["repos"]}


def projects_here(state: Path) -> set[Key]:
    return set(project_scopes(state))


def assignments(state: Path, names: Collection[str], *, local: bool = False) -> dict[str, tuple[str, str, float]]:
    places = kept_messages.places(state)
    if local:
        places = {**places, threads.machine(): ""}
    ask = "SELECT thread,lead,at FROM json_each(?) k CROSS JOIN desk_led d ON d.thread=k.value"
    with migration_view.opened(desk.store(state), 0.2) as db:
        rows = db.execute(ask, (json.dumps(sorted(names)),)).fetchall() if db else []
    return {name: (lead, places[machine], at) for name, lead, at in rows if (machine := neighbours.address(lead)[0]) in places}


def _remote(prompt: str, ask: Row, order: Order, assignment: tuple[str, str, float], expected: str) -> str:
    lead, called, at = assignment
    if not 0 < at <= order.began:
        return ""
    prefix = "It lies on another machine, in the folder "
    lines = [line for line in prompt.partition("\nTHE WRITER CLAIMS")[0].splitlines() if line.startswith("It lies ")]
    if len(lines) != 1 or not lines[0].startswith(prefix):
        return ""
    quoted, _, _ = lines[0][len(prefix) :].partition(". Your `~/.config/agent-harness/host.toml`")
    with suppress(ValueError):
        (folder,) = shlex.split(quoted)
        if rooted(folder) and digest([ask["machine"], ask["repo"], order, lead, called, folder, prompt]) == expected:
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
    paths = {str(file.relative_to(root)) for root in roots if rooted(root) and file.is_relative_to(root) and file != PurePosixPath(root)}
    return paths.pop() if len(paths) == 1 else None


TARGET: Final = re.compile(r"\[([^\[\]:]+):([1-9]\d{0,8})(?:[-–]([1-9]\d{0,8}))?\]\((?:file://)?(/[^():\s]+):\2\)")


def _targets(part: str, folder: str) -> str:
    if not folder or folder not in part:
        return part
    good, rest, _ = pieces.findings(part)
    verified: list[str] = []
    for row in (*good, *rest):
        if folder in row:
            fields = row.split(" · ")
            if len(fields) != 3 or row.count("](") != 1 or not (link := TARGET.fullmatch(fields[1])):
                continue
            label, start, end, target = link.groups()
            path = relative(target, (folder,))
            if not path or not target.startswith(folder + "/") or end and int(end) < int(start):
                continue
            if label != target and (not relative(label, ()) or not ("/" + path).endswith("/" + label)):
                continue
            fields[1] = f"{target}:{start}"
            row = " · ".join(fields)
        verified.append(f"- {row}")
    return "\n".join(verified)


_SAME_DAY_FORMAT: Final = "6f8b3eb021969a3f"


def _same_day(prompt: str, id_: str, order: Order, ask: Row, project: str, assignment: tuple[str, str, float]) -> str:
    lead, called, at = assignment
    if id_ in ask.get("forms", {}) or not 0 < at <= order.began or order.state != readings.GO:
        return ""
    with suppress(ValueError):
        unit, proof = ask["same_day"][id_]
        head, first, use, real, remove, rules, place, claims, leave, end, example, go = prompt.split("\n\n")
        start, asked, quote = first.split("\n")
        if head != f"{readings.mark(id_)} You are the independent reader of a finished piece, {unit}.":
            return ""
        revisions = f"{order.base[:12]}..{order.tip[:12]}"
        if use.count(revisions) != 2 or rules.count(order.base[:12]) != 1 or example.count(f"VERDICT {id_} FIX {order.tip}") != 1:
            return ""
        use = use.replace(revisions, "RANGE")
        rules = rules.replace(order.base[:12], "BASE")
        example = example.replace(f"VERDICT {id_} FIX {order.tip}", "VERDICT")
        if digest([start, quote, use, real, remove, rules, leave, end, example, go]) != _SAME_DAY_FORMAT:
            return ""
        if digest([ask["machine"], ask["repo"], order, lead, called, project, head, asked, place, claims]) == proof:
            return unit
    return ""


def _matches(
    order: Order,
    project: str,
    answer: str,
    wanted: Mapping[str, str],
    roots: Collection[str] = (),
    *,
    form: str = "",
    remote: str = "",
    original_unit: str = "",
    tickets: Mapping[str, str] | None = None,
) -> list[str]:
    clean = pieces.prose(answer)
    found: list[str] = []
    for section in (readings.OLDER, readings.SAME_DAY, readings.TOO_MUCH):
        due = section != readings.OLDER
        part = _targets(pieces.below(clean, section), remote)
        reproduce = form == readings.REPRODUCE_FORM and not due
        items = older_read.reproduced(part, order.base, []) if reproduce else older_read.entries(part, due, set(), [], out=section == readings.TOO_MUCH)
        for item in items:
            if (
                not reproduce
                and form in (readings.SHORT_FORM, readings.REPRODUCE_FORM)
                and not item.out
                and not readings.real(True, f"{item.what} {item.day}", True)
            ):
                continue
            if item.base and not (order.tip if due else order.base).startswith(item.base):
                continue
            what = item.what[:3000]
            if due:
                if not project or item.piece and order.ticket and item.piece != order.ticket:
                    continue
                if original_unit and section == readings.SAME_DAY and not item.piece:
                    if item.weight != "MEDIUM" or not item.path or not relative(item.path, ()):
                        continue
                    number = older.number(project, original_unit, what)
                    if not tickets or number not in tickets:
                        continue
                else:
                    number = older.number(project, item.piece or order.ticket or order.unit, what)
            else:
                number = older.number("", item.path, item.line, what)
            if remote and PurePosixPath(item.path).is_relative_to(remote) and (not due or not tickets or tickets.get(number) != order.ticket):
                continue
            path = relative(item.path, roots)
            if path is not None and number in wanted and _entry(item.weight, what, path, item.line) == wanted[number]:
                found.append(number)
    return found


def answered(ask: Row, state: Path | None = None) -> Row:
    if ask["machine"] != threads.machine():
        return {}
    if "older" in ask:
        from harness_core import review_older

        return review_older.answer(state, ask) if state else {}
    if "archive" in ask:
        from harness_core import review_archive

        return review_archive.answer(state, ask) if state else {}
    orders = {id_: Order(*row) for id_, row in ask["orders"].items()}
    forms: dict[str, str] = ask.get("forms", {})
    reply: Row = {"request": digest(ask)}
    if forms:
        reply["forms"] = forms
    names = {one.thread for one in orders.values() if one.thread.startswith(readings.OURS)}
    with (
        t3_runs.table_reader(_COLUMNS, _INDEXES, functions=("json_extract",)) as db,
        t3_runs.deadline(db, time.monotonic() + 1 if ask.get("issued") or ask.get("assignment") else None),
    ):
        rows = db.execute(_FINAL, (json.dumps(sorted(names)),)).fetchall()
    issued: dict[str, str] = ask.get("issued", {})
    assigned: dict[str, tuple[str, str, float]] = {}
    projects: set[Key] = set()
    chain: dict[str, str] = ask.get("chain", {})
    receipts: dict[str, str] = {}
    if (issued or ask.get("assignment") or chain) and state:
        with suppress(*readings.broken()):
            projects = projects_here(state)
            assigned = assignments(state, names, local=bool(chain or ask.get("assignment")))
            if chain:
                from harness_core import review_replacement

                receipts = review_replacement.received(state, names)
    if chain and (not ask.get("history") or names != receipts.keys() or names != chain.keys()):
        return {}
    offered = {project for project, repo in projects if repo == ask["repo"]}
    seen: set[str] = set()
    found: Row = {}
    records: Row = {}
    confirmed: set[str] = set()
    last = local = ""
    sequence: defaultdict[str, list[str]] = defaultdict(list)
    for name, project, title, root, checkout, run, ordinal, status, start, asked, prompt, message, answer in rows:
        prompt = prompt or ""
        again = prompt.startswith(who_hears.OURS) and prompt.endswith("Write it again in its form, under the same heading.")
        id_ = last if again else readings.marked(prompt) if prompt.startswith("[reading ") else ""
        last = ""
        if chain:
            if (
                id_ not in orders
                or orders[id_].thread != name
                or name not in assigned
                or asked != run
                or again
                or status != "completed"
                or not answer
                or (project, ask["repo"]) not in projects
            ):
                return {}
            lead, called, since = assigned[name]
            stamp = digest([lead, called, ask["repo"], project, threads.one_line(title, 80), receipts[name]])
            if not 0 < since <= orders[id_].began or stamp != chain[name] or ordinal != len(sequence[name]) + 1 or ordinal == 1 and name != readings.OURS + id_:
                return {}
            sequence[name].append(id_)
        if id_ not in orders or (order := orders[id_]).thread != name:
            if ask.get("history") and prompt.startswith("[reading ") and status == "completed":
                return {}
            continue
        if not again:
            if expected := ask.get("assignment"):
                if name not in assigned or asked != run or (project, ask["repo"]) not in projects:
                    return {}
                lead, called, since = assigned[name]
                assignment = [lead, called, ask["repo"]]
                if ask.get("replacement") == id_:
                    if ordinal != 1 or name != readings.OURS + id_:
                        return {}
                    assignment.append(digest([id_, project, threads.one_line(title, 80), answer]))
                if not 0 < since <= order.began or digest(assignment) != expected:
                    return {}
            if id_ in seen:
                found[id_] = []
                records.pop(id_, None)
                continue
            seen.add(id_)
            if readings.seconds(start) != order.began or not marked(prompt, id_, order):
                continue
            issuer, folder = ask.get("folders", {}).get(id_, ("", ""))
            local = _local(prompt, order.tip, folder) if issuer == project else ""
        previous = found.pop(id_, [])
        if status != "completed" or not answer or order.project and order.project != project:
            continue
        last = id_
        if ask.get("history"):
            records.setdefault(id_, []).append([run, prompt, answer])
        form = forms.get(id_, "")
        if not agrees(order, id_, answer, form):
            continue
        remote = original_unit = ""
        identified = order.project == project or order.project == "" and len(offered) == 1
        if id_ in issued and name in assigned and asked == run and ordinal == 1 and name == readings.OURS + id_ and identified and project in offered:
            remote = _remote(prompt, ask, order, assigned[name], issued[id_])
            if not remote and id_ in ask.get("same_day", {}):
                original_unit = _same_day(prompt, id_, order, ask, threads.one_line(title, 80), assigned[name])
        if remote and remote + "/" not in answer:
            remote = ""
        matches = _matches(
            order,
            threads.one_line(title, 80),
            answer,
            ask["wanted"],
            (root, checkout, local, remote),
            form=form,
            remote=remote,
            original_unit=original_unit,
            tickets=ask.get("tickets"),
        )
        stamp = digest([project, root, checkout, local, run, ordinal, prompt, message, answer, previous])
        if remote or original_unit:
            confirmed.add(id_)
            stamp = digest([stamp, issued[id_], assigned[name]])
        found[id_] = [[number, stamp] for number in matches]
    if chain:
        if found.keys() != orders.keys() or seen != orders.keys():
            return {}
        return {**reply, "records": records, "sequence": dict(sequence)}
    if ask.get("history"):
        return {**reply, "records": {key: records[key] for key in found if key in records}, "last": last, "assignment": ask.get("assignment")}
    return {
        **reply,
        "matches": {key: value for key, value in found.items() if value},
        "issued": sorted(confirmed),
        "unique_project": len(offered) == 1,
    }


_ORDERS: Final = f"""
    SELECT r.id, r.thread, r.repo, r.base, r.tip, r.state, r.reader, r.began, r.ended, r.target, r.found,
           h.about ->> '$.project', h.about ->> '$.ticket', h.at, h.about ->> '$.said', h.lead, h.unit, r.at, h.about ->> '$.piece.folder', {readings.PROMPT_SQL}
      FROM json_each(?) k CROSS JOIN readings r ON r.repo = k.value AND r.at >= ?2 AND r.state IN ('go','fix')
      JOIN reading_hands h ON h.thread = r.thread AND h.tip = r.tip AND h.unit = r.unit AND h.lead = r.lead
     WHERE json_valid(h.about) AND h.about ->> '$.piece.repo' = r.repo AND h.about ->> '$.piece.tip' = r.tip
       AND h.about ->> '$.piece.base' = r.base AND h.at > 0 AND h.at <= h.about ->> '$.said'
       AND h.about ->> '$.said' <= r.at AND r.at <= r.ended AND r.began > 0 AND NOT r.halted
       AND length(r.base) IN (40,64) AND length(r.tip) IN (40,64) AND r.thread <> ''
"""


class _Hand(NamedTuple):
    machine: str
    writer: str
    project: str
    repo: str
    unit: str
    order: Order
    lead: str
    said: float
    folder: str
    version: str = ""


class _Proof(NamedTuple):
    stamp: str
    earlier: str
    included: tuple[str, ...]
    same_day: str = ""
    project_name: str = ""


def historical_orders(
    state: Path, repos: set[str], since: float, candidates: Mapping[str, readings.Reading] | None
) -> tuple[list[tuple[Any, ...]], dict[str, str]]:
    with migration_view.opened(readings.store(state)) as db:
        if not db:
            return [], {}
        query = _ORDERS
        if candidates is None:
            query += """ AND h.began = r.began AND h.over >= r.ended AND h.about ->> '$.ticket' = ''
                     AND json_type(h.about, '$.piece.mends') IS NULL AND json_type(h.about, '$.order') IS NULL"""
        rows = db.execute(query, (json.dumps(sorted(repos)), since)).fetchall()
        raw = dict(
            db.execute(
                """SELECT r.id,h.about -> '$.piece' FROM json_each(?) k CROSS JOIN readings r ON r.id=k.value
                JOIN reading_hands h ON h.thread=r.thread AND h.tip=r.tip""",
                (json.dumps(sorted(candidates) if candidates is not None else [row[0] for row in rows]),),
            )
        )
    return rows, raw


def writer_projects(writers: Collection[str], until: float) -> dict[tuple[str, str, str], str]:
    sql = f"""SELECT t.thread_id, t.project_id, json_extract(t.payload_json, '$.worktreePath'), p.workspace_root, p.title
                FROM json_each(?) k CROSS JOIN {_T} t ON t.thread_id = k.value
                JOIN {_P} p ON t.project_id=p.project_id WHERE t.deleted_at IS NULL AND p.deleted_at IS NULL"""
    with t3_runs.table_reader({_T: _COLUMNS[_T], _P: _COLUMNS[_P]}, {}, functions=("json_extract",)) as db, t3_runs.deadline(db, until):
        return {
            (writer, project, folder or root): threads.one_line(title or "", 80)
            for writer, project, folder, root, title in db.execute(sql, (json.dumps(sorted(writers)),))
        }


def _issued(state: Path, here: str, candidates: Mapping[str, _Hand], past: Mapping[str, tuple[str, _Hand, float]]) -> dict[str, _Proof]:
    if not candidates or not here or here != threads.machine() or not (called := neighbours.name_here(state)):
        return {}
    projects = projects_here(state)
    writers = {one.writer for one in candidates.values()}
    until = time.monotonic() + 1
    known = writer_projects(writers, until)
    keys = [[id_, one.writer, one.order.tip] for id_, one in candidates.items()]
    query = """SELECT k.value ->> 0,h.about -> '$.piece' FROM json_each(?) k CROSS JOIN reading_hands h
             ON h.thread=k.value ->> 1 AND h.tip=k.value ->> 2"""
    with migration_view.opened(readings.store(state), 0.2) as db:
        if not db:
            return {}
        with t3_runs.deadline(db, until):
            rows = db.execute(query, (json.dumps(keys),)).fetchall()
    found: dict[str, _Proof] = {}
    for id_, raw in rows:
        machine, writer, project, repo, unit, order, lead, said, folder, version = candidates[id_]
        if (project, repo) not in projects:
            continue
        with suppress(*readings.broken()):
            fields = json.loads(raw)
            if folder != fields["folder"] or (writer, project, folder) not in known:
                continue
            piece = readings.Piece(**(fields | {"folder": Path(folder)}))
            if (piece.repo, piece.base, piece.tip) != (repo, order.base, order.tip):
                continue
            supplied = version or (readings.SHORT_FORM if repo in reading_order.HERE_FIRST else readings.ORDINARY_FORM)
            prompt = reading_order.replay(id_, unit, piece, readings.Step(""), called, version=supplied)
            earlier = ""
            before = [past[oid] for oid in piece.older if oid != piece.base and oid in past]
            if before:
                ((earlier, previous, ended),) = before
                if (
                    (previous.writer, previous.project, previous.repo, previous.unit, previous.lead, previous.folder, previous.order.ticket)
                    != (writer, project, repo, unit, lead, folder, order.ticket)
                    or previous.order.state != readings.GO
                    or not 0 < ended < said
                    or previous.order.thread == order.thread
                ):
                    continue
                head, _, rest = prompt.partition("\n")
                prompt = f"{head} Another reader has read {previous.order.tip} of it.\n{rest}"
            origin = join((here, writer))
            same_day = ""
            if (
                not version
                and not earlier
                and supplied == readings.SHORT_FORM
                and order.state == readings.GO
                and order.ticket
                and piece.asked
                and "mends" not in fields
            ):
                title = known[writer, project, folder]
                parts = prompt.split("\n\n")
                if title and len(parts) == 12:
                    same_day = digest([machine, repo, order, origin, called, title, parts[0], f"Asked: {piece.asked}", parts[6], parts[7]])
            found[id_] = _Proof(
                digest([machine, repo, order, origin, called, folder, prompt]), earlier, tuple(piece.older), same_day, known[writer, project, folder]
            )
    return found


def recover(
    state: Path,
    world: desk.World,
    hands: Collection[readings.Hand],
    marks: Mapping[Key, Marks],
    links: Mapping[Key, list[Source]],
    there: Callable[[str, Row], Row],
    *,
    issuer_projects: dict[str, str] | None = None,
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
    forms: dict[str, str] = {}
    tickets = {(one.repo, one.ticket) for one in board.values() if one.id in wanted and one.repo}
    historical = {one.repo for one in board.values() if one.id in wanted and one.repo and one.weight == "MEDIUM"}
    peers: dict[str, str] = {}
    if tickets:
        with suppress(*readings.broken()):
            peers = kept_messages.places(state)
    candidates: dict[str, _Hand] = {}
    past: dict[str, tuple[str, _Hand, float]] = {}
    copies = Counter(row[4] for row in rows)
    for row in rows:
        id_, writer, repo, base, tip, vote, reader, began, ended, raw, found, project, ticket, _, said, lead, unit, _, folder, version = row
        if copies[tip] != 1:
            continue
        if (repo, project) not in projects:
            continue
        machine, thread = neighbours.address(reader)
        target = json.loads(raw)
        if not machine or not thread.startswith(readings.OURS) or not target or target.get("environmentId", machine) != machine:
            continue
        by[machine, repo][id_] = Order(thread, tip, base, vote, began, ticket, "" if ticket else unit, target.get("projectId", ""), digest(json.loads(found)))
        given = _Hand(machine, writer, project, repo, unit, by[machine, repo][id_], lead, said, folder, version)
        past[tip] = id_, given, ended
        if machine == world.here and folder:
            folders[id_] = (project, folder)
        elif (
            machine != world.here
            and machine in peers
            and ((repo, ticket) in tickets or repo in historical and vote == readings.GO)
            and thread == readings.OURS + id_
            and rooted(folder)
        ):
            candidates[id_] = given
        if version:
            forms[id_] = readings.verdict_form(version)
        originals[id_] = repo, writer, reader, tip, project, digest(row if version else row[:-1])
    issued: dict[str, _Proof] = {}
    with suppress(*readings.broken()):
        issued = _issued(state, world.here, candidates, past)
    result: defaultdict[Key, list[Source]] = defaultdict(list)
    for (machine, scope), orders in by.items():
        needed = {number: mark for number, mark in wanted.items() if (scope, number) in requested}
        request: Row = {"machine": machine, "repo": scope, "orders": orders, "wanted": needed}
        if issued_forms := {key: forms[key] for key in orders if key in forms}:
            request["forms"] = issued_forms
        if machine == world.here:
            request["folders"] = {key: folders[key] for key in orders if key in folders}
        elif verified := {key: issued[key].stamp for key in orders if key in issued}:
            request["issued"] = verified
            if same_day := {
                key: (candidates[key].unit, issued[key].same_day) for key in verified if key not in forms and issued[key].same_day and scope in historical
            }:
                request["same_day"] = same_day
            request["tickets"] = {key: board[key].ticket for key in needed if board[key].repo == scope}
        proof = there(machine, {"do": "reader-stands", "readers": [], "evidence": request}).get("evidence", {})
        if proof.get("request") != digest(request):
            return {}
        confirmed: set[str] = set(proof.get("issued", ()))
        if not confirmed <= set(request.get("issued", ())):
            return {}
        for id_, answers in proof["matches"].items():
            if id_ not in orders:
                return {}
            if id_ in confirmed and not orders[id_].project and proof.get("unique_project") is not True:
                return {}
            if id_ in issued_forms and proof.get("forms") != issued_forms:
                continue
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
                source = (existing[0] if existing else source)._replace(evidence=digest([stamp, reply, one]))
                if id_ in confirmed:
                    verified_order = issued[id_]
                    source = source._replace(
                        evidence=digest([source.evidence, verified_order.stamp]),
                        earlier=verified_order.earlier,
                        included=verified_order.included,
                    )
                    if issuer_projects is not None and verified_order.earlier:
                        issuer_projects[id_] = verified_order.project_name
                result[repo, number].append(source)
    return result


def successive(
    state: Path, its: readings.Known, hand: readings.Hand, earlier: readings.Earlier, called: str, there: Callable[[str, Row], Row]
) -> dict[str, tuple[readings.Piece, str, str, str]]:
    orders = {step.order.id: step.order for step in earlier.following}
    repo = hand.about["piece"]["repo"]
    rows, raw = historical_orders(state, {repo}, its.world.at - readings.KEPT_S, orders)
    peers = kept_messages.places(state)
    here = its.world.here
    readers = {join(o.reader) for o in orders.values()}
    selected = sorted((row for row in rows if row[6] in readers), key=lambda row: row[17])
    if [row[0] for row in selected] != list(orders):
        return {}
    requests: dict[str, Row] = {}
    pieces_by_id: dict[str, tuple[readings.Piece, str]] = {}
    by_thread: defaultdict[str, list[str]] = defaultdict(list)
    previous = earlier.refused
    for row in selected:
        id_, writer, _, base, tip, vote, reader, began, ended, target, found, project, ticket, at, said, lead, unit, when, folder, version = row
        form = readings.verdict_form(version)
        one = orders[id_]
        machine, name = one.reader
        if (
            not called
            or (machine != here and machine not in peers)
            or not previous
            or previous.ended >= said
            or (writer, project, ticket, lead, unit, folder)
            != (hand.thread, hand.about["project"], hand.about["ticket"], join(hand.lead), hand.unit, selected[0][18])
            or (base, tip, vote, reader, began, ended, at, when, form)
            != (one.base, one.tip, one.state, join(one.reader), one.began, one.ended, one.handed, one.at, one.form)
            or json.loads(target) != one.target
            or json.loads(found) != one.found
            or one.target.get("environmentId", machine) != machine
            or ended > hand.about["said"]
            or not rooted(folder)
        ):
            return {}
        previous = one
        request = requests.setdefault(machine, dict(machine=machine, repo=repo, history=True, chain={}, orders={}, wanted={}))
        if one.receipt:
            reviewed = its.reviewed[writer, tip]
            request["chain"][name] = digest([join(one.writer), "" if machine == here else called, repo, reviewed.project_id, earlier.project_name, one.receipt])
        if name not in request["chain"]:
            return {}
        by_thread[name].append(id_)
        request["orders"][id_] = Order(name, tip, base, vote, began, ticket, unit, one.target.get("projectId", ""), digest(one.found))
        if form:
            request.setdefault("forms", {})[id_] = form
        fields = json.loads(raw[id_])
        pieces_by_id[id_] = readings.Piece(**(fields | {"folder": Path(folder)})), version
    result: dict[str, tuple[readings.Piece, str, str, str]] = {}
    for machine, request in requests.items():
        reply = there(machine, {"do": "reader-stands", "readers": [], "evidence": request}).get("evidence", {})
        if (
            reply.get("request") != digest(request)
            or reply.get("forms") != request.get("forms")
            or reply.get("sequence") != {name: by_thread[name] for name in request["chain"]}
            or reply["records"].keys() != request["orders"].keys()
        ):
            return {}
        for id_, records in reply["records"].items():
            ((_, prompt, answer),) = records
            result[id_] = *pieces_by_id[id_], prompt, answer
    return result


def history(
    state: Path,
    old: readings.Reading,
    hand: readings.Hand,
    now: float,
    there: Callable[[str, Row], Row],
    *,
    paired: bool = False,
    replacement: str = "",
    expected: Mapping[str, str] | None = None,
) -> str:
    machine, thread = old.reader
    sql = _ORDERS + " AND r.reader = ?3 ORDER BY r.at, r.id"
    with migration_view.opened(readings.store(state)) as db:
        if not db:
            return ""
        rows = db.execute(sql, (json.dumps([old.repo]), now - readings.KEPT_S, "\t".join(old.reader))).fetchall()
    orders: dict[str, Order] = {}
    for row in rows:
        id_, writer, repo, base, tip, vote, reader, began, ended, raw, found, project, ticket, _, _, lead, unit, _, _, _ = row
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
    request: Row = {"machine": machine, "repo": old.repo, "orders": orders, "wanted": {}, "history": True}
    called = ""
    if paired or replacement or expected:
        if any((row[1], row[12], row[15], row[16], row[18]) != (hand.thread, hand.about["ticket"], join(hand.lead), hand.unit, rows[-1][18]) for row in rows):
            return ""
        if rows[-1][0] != old.id:
            return ""
        if (not expected or machine != old.writer[0]) and (not (called := neighbours.name_here(state)) or machine not in kept_messages.places(state)):
            return ""
        assignment = [join(old.writer), called, old.repo]
        if replacement:
            request["replacement"] = old.id
            assignment.append(replacement)
        request["assignment"] = digest(assignment)
    elif hand.about.get("integration", {}).get("returns"):
        if rows[-1][0] != old.id:
            return ""
        if machine != old.writer[0] and (not (called := neighbours.name_here(state)) or machine not in kept_messages.places(state)):
            return ""
        request["assignment"] = digest([join(old.writer), called, old.repo])
    if forms := {row[0]: readings.verdict_form(row[-1]) for row in rows if row[-1]}:
        request["forms"] = forms
    reply = there(machine, {"do": "reader-stands", "readers": [], "evidence": request}).get("evidence", {})
    if reply.get("forms") != request.get("forms"):
        return ""
    if (
        reply.get("assignment") != request.get("assignment")
        or reply.get("request") != digest(request)
        or reply["records"].keys() != orders.keys()
        or reply["last"] != rows[-1][0]
    ):
        return ""
    if expected:
        if list(orders) != list(expected):
            return ""
        for key, task in expected.items():
            records = reply["records"][key]
            if len(records) != 1:
                return ""
            _, prompt, answer = records[0]
            start, refresh, rest = prompt.partition("\n\nYou begin anew with this:")
            if start != task or not agrees(orders[key], key, answer, forms.get(key, "")):
                return ""
            if refresh:
                original, _, final = rest.partition("\n## Your first order\n")[2].partition("\n## Your last answer\n")
                first = next(iter(expected))
                if (
                    key == first
                    or original.strip() != readings.told_of(expected[first])
                    or not final.strip().startswith(readings.told_of(reply["records"][first][0][2]))
                ):
                    return ""
    recorded: list[str] = []
    for index, row in enumerate(rows):
        id_, writer, repo, base, tip, vote, reader = row[:7]
        recorded.append(f"Reading {id_} by {reader} for {writer}, {vote.upper()} on {base}..{tip}")
        for n, (_, prompt, answer) in enumerate(reply["records"][id_]):
            if paired and not n:
                prefix = prompt.partition("\n## Your first order")[0].partition("\n## Previous review")[0]
                location = readings.remote_location(Path(row[18]), tip, called)
                lines = prefix.splitlines()
                role = (
                    f"You have read {rows[index - 1][4]} of {hand.unit}. Now there is {tip}."
                    if index
                    else f"You are the independent reader of a finished piece, {hand.unit}."
                )
                if not prefix.startswith(f"{readings.mark(id_)} {role}") or [line for line in lines if line.startswith("It lies ")] != [location]:
                    return ""
                if [line for line in lines if line.startswith("The commit: ")] != [f"The commit: {tip}. What is new: git diff {base[:12]} {tip[:12]}"]:
                    return ""
            recorded.extend((readings.told_of(prompt), readings.told_of(answer)))
    return "\n\n".join(recorded)
