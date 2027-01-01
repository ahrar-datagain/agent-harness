import json
import re
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Final, NamedTuple

from harness_core import (
    colophon_tickets,
    desk,
    files,
    migration_view,
    neighbours,
    neighbours_list,
    older,
    older_git,
    older_read,
    older_told,
    paths,
    places_trip,
    read_words,
    readings,
    running,
    threads,
    waiting,
    who_has,
    who_hears,
    words,
)
from harness_core.errors import HarnessError
from harness_core.leak import repository
from harness_core.neighbours_list import digest
from harness_core.older import FOUND, Row, Word
from harness_core.older_read import Finding, Said

if TYPE_CHECKING:
    from harness_core import older_linked

MARKS: Final = (
    *(f"## {one}" for one in (readings.OLDER, readings.SAME_DAY, readings.TOO_MUCH)),
    "READY ",
    ".md",
)
KEPT_S: Final = 30 * 86_400
_ANSWERS: Final = re.compile(r"(?m)^(?:.{0,40}\bIS IT THAT\W+(?:yes|no|nobody|part)\b|\W*VERDICT \w+ (?:GO|FIX) [0-9a-f]{40,64}\b)")


def look(state: Path, world: desk.World, now: float) -> None:
    from harness_core import older_linked

    files.ensure_private_dir(older.store(state).parent, base=state)
    at = older.store(state).with_suffix(".lock")
    with files.exclusive_lock(at, timeout_s=0), repository.within(30):
        read: Row = older.kept(state, "read")["read"]
        said, read["cursor"] = older_read.messages(world.here, read.get("cursor", {}), now, MARKS)
        texts = [one for one in said if not one.first]
        pages, _ = older_read.pages(read.setdefault("pages", {}), said, world.here, now)
        roots = {one.reader: one.root for one in said if one.root}
        texts += [
            Said(one.who, one.at, "", one.text, roots.get(one.who) or str(Path(one.path).parent), one.path, thread=one.who[1])
            for one in pages
            if now - one.at < older_read.WATCHED_S and _ANSWERS.search(one.text)
        ]
        found, odd = take(state, world, texts, now, automatic=True, pending=read.setdefault("pending_reports", {}), receipts=read.get("said", {}))
        collected, delivered = _collected(state, world)
        _odd(state, world, read, odd, now)
        live = named(state, world, now)
        tickets: dict[str, str] = {}
        had = older.over(state, world, live["of"], now, tickets=tickets)
        with migration_view.writing(state, older.store(state), 1) as db:
            retained = migration_view.kept(db, "out") if any(word.piece and word.verified for word in found) else {}
            new = _fresh(read, [*found, *collected], now, tickets, retained)
            older.stage(db, now, new, tickets, had)
            neighbours_list.keep(db, now, read=read, live=live)
        older_linked.delivered(state, delivered)
    older_told.places(state, world)


def _odd(state: Path, world: desk.World, read: Row, odd: Sequence[tuple[Said, str]], now: float) -> None:
    told: Row = read.setdefault("wrong", {})
    for key in [key for key, row in told.items() if now - row[0] > 7 * 86_400]:
        who_hears.matter(state, f"faults:report:{key}", "", "")
        del told[key]
    for one, why in odd:
        if (key := digest([one.reader, why])) in told:
            continue
        told[key] = [now]
        if older_told.sends(state, world, one.reader, key, f"{why} Write it again in its form, under the same heading.", now):
            continue
        title = world.titles.get(world.now(one.reader), ("", 0))[0]
        with suppress(HarnessError):
            title = title or waiting.titles([one.reader[1]]).get(one.reader[1], "")
        text = f"“{desk.unit_of(title) or 'A reader'}” has ended, and nobody could take this out of its {one.file or 'answer'} of {clock(one.at)}: {why}"
        who_hears.matter(state, f"faults:report:{key}", "FAULTS", text[: desk.LETTERS], folder=Path(one.root) if one.root else None)


def report_key(number: str, who: Sequence[str], base: str, piece: str = "", group: str = "", kind: str = FOUND) -> str:
    return digest([kind, number, piece, who, base, group])


def _evidence(word: Word) -> str:
    if (
        word.kind == FOUND
        and word.verified
        and word.project
        and word.piece
        and word.piece != older.NAMELESS
        and word.what
        and word.path
        and word.line > 0
        and word.at > 0
        and len(word.who) == 2
        and all(word.who)
        and all(not threads.TICKET.fullmatch(key) or key.partition("-")[0] == word.project for key in (word.piece, word.ticket))
    ):
        return digest(word._replace(id=""))
    return ""


def _previous(wanted: Mapping[str, list[int]], known: Row, retained: Row, now: float) -> dict[str, set[str]]:
    prior = defaultdict[str, set[str]](set)
    for key in known:
        proof, sep, number = key.partition(":")
        if sep and proof in wanted and re.fullmatch("[0-9a-f]{8}", number):
            prior[proof].add(number)
    for source, old in older.told(retained).items():
        if old.piece and (proof := _evidence(old)) in wanted and source == older.source(old) and re.fullmatch("[0-9a-f]{8}", old.id):
            prior[proof].add(old.id)
            known.setdefault(f"{proof}:{old.id}", now)
    return prior


def _identities(words: Sequence[Word], *, known: Row | None = None, retained: Row | None = None, now: float = 0) -> dict[int, tuple[str, str]]:
    groups = defaultdict[str, list[int]](list)
    for n, word in enumerate(words):
        if word.piece and (proof := _evidence(word)):
            groups[proof].append(n)
    prior = _previous(groups, known, retained or {}, now) if groups and known is not None else {}
    result: dict[int, tuple[str, str]] = {}
    for proof, indices in groups.items():
        first = words[indices[0]]
        key = older.number(first.project, first.piece, first.what)
        aliases = {older.number("", first.piece, first.what), key}
        seen = prior.get(proof, set())
        numbers = {words[n].id for n in indices}
        named = (numbers | seen) - aliases
        preferred = ""
        if len(named) <= 1:
            if not seen:
                preferred = next(iter(named), key if len(numbers) > 1 else "")
            elif len(seen) == 1:
                preferred = next(iter(seen))
            elif seen & named:
                preferred = next(iter(named))
        for n in indices:
            number = preferred or words[n].id
            result[n] = number, f"{proof}:{number}"
    return result


def _fresh(read: Row, found: Sequence[Word], now: float, tickets: Mapping[str, str] | None = None, retained: Row | None = None) -> list[Word]:
    known: Row = {key: at for key, at in read.get("said", {}).items() if now - at < KEPT_S}
    read["said"] = known
    identities = _identities(found, known=known, retained=retained, now=now)
    new: list[Word] = []
    for n, word in enumerate(found):
        if n in identities:
            number, key = identities[n]
            word = word._replace(id=number)
            if report_key(number, word.who, word.base, word.piece, word.group, word.kind) in known:
                continue
        elif tickets and not word.verified and older.repaired(word, tickets):
            key = older.observation(word)
        else:
            key = report_key(word.id, word.who, word.base, word.piece, word.group, word.kind)
        if key not in known:
            known[key] = now
            new.append(word)
    return new


def piece_of(one: Finding, reading: readings.Reading | None) -> str:
    return "" if one.piece is None else one.piece or (reading and (reading.ticket or reading.unit)) or older.NAMELESS


def _word(one: Finding, at: float, seen: str, name: str, who: threads.Address) -> Word:
    return Word(
        FOUND,
        at,
        weight=one.weight if one.weight in older.WEIGHTS else "MEDIUM",
        what=one.what[:3000],
        path=one.path,
        line=one.line,
        also=one.also[:600],
        day=one.day[:1200],
        came=one.came,
        known=one.known[:600],
        base=one.base or seen,
        by=f"{name} ({one.source})" if one.source else name,
        who=[*who],
    )


def _collected(state: Path, world: desk.World) -> tuple[list[Word], set[str]]:
    from harness_core import older_linked, review_evidence

    pending = older_linked.pending(state)
    if not pending:
        return [], set()
    repos = older.repositories(state)
    rows: list[tuple[Word, Finding, list[str]]] = []
    keys: list[tuple[str, Row]] = []
    writers = {neighbours.address(o["writer"])[1] for _, _, report in pending if (o := report["collector"]).get("direct")}
    projects: set[tuple[str, str]] = set()
    current_writers: set[tuple[str, str]] = set()
    if writers:
        with suppress(*readings.broken()):
            projects = review_evidence.projects_here(state)
            current_writers = {(name, project) for name, project, _ in review_evidence.writer_projects(writers, time.monotonic() + 1)}
    reviewed: dict[int, str] = {}
    for key, at, report in pending:
        order = report["collector"]
        if order["repo"] not in repos:
            continue
        one = Finding(*report["fault"])
        word = _word(one, at, order["base"], f"reading {order['id']}", neighbours.address(order["reader"]))
        if order.get("direct"):
            writer, reader = neighbours.address(order["writer"]), neighbours.address(order["reader"])
            if (
                writer[0] != world.here
                or world.now(writer) != writer
                or world.now(reader) != reader
                or (writer[1], report["project"]) not in current_writers
                or (report["project"], order["repo"]) not in projects
                or not repository.OID.fullmatch(order["base"])
                or not repository.OID.fullmatch(order["tip"])
                or not order["base"].startswith(one.base)
            ):
                continue
            word = word._replace(base=order["base"])
            reviewed[len(rows)] = order["tip"]
        rows.append((word._replace(told=True), one, [order["repo"]]))
        keys.append((key, report))
    words_ = _placed(rows, repos, reviewed=reviewed)
    current = older.repositories(state) if reviewed else {}
    placed: dict[str, Word] = {}
    for (key, report), word in zip(keys, words_, strict=True):
        if report["collector"].get("direct") and (
            not word.verified
            or current.get(word.repo) != repos[word.repo]
            or not word.project
            or report["ticket"]
            and word.project != report["ticket"].partition("-")[0]
        ):
            continue
        if word.repo:
            placed[key] = word
    return list(placed.values()), set(placed)


def _original(order: readings.Reading) -> str:
    return digest([order.id, order.writer, order.reader, order.unit, order.repo, order.base, order.tip, order.ticket, order.form])


def _titles(world: desk.World, who: threads.Address, repo: str) -> set[str]:
    saved, previous = world.origins.get(who, ("", ()))
    present = world.projects.get(who, "") if repo in world.repos.get(who, ()) else ""
    return {present, saved if repo in previous else ""} - {""}


def _known_number(world: desk.World, order: readings.Reading, word: Word, blank: str, number: str) -> bool:
    if number == blank:
        return True
    if word.id not in (blank, older.number(word.project, word.piece, word.what)):
        return False
    names = _titles(world, order.writer, order.repo) | _titles(world, order.reader, order.repo)
    return any(older.number(name, word.piece, word.what) == number for name in names)


def _bound(order: readings.Reading, word: Word) -> bool:
    return bool(
        order.state in (readings.GO, readings.FIX)
        and 0 < order.began <= word.at <= order.ended
        and order.reader == tuple(word.who)
        and order.tip == word.base
        and order.repo == word.repo
        and word.piece == (order.ticket or order.unit)
        and _evidence(word)
    )


def _report_id(reader: threads.Address, message: str, file: str, at: float, votes: Sequence[tuple[str, str]], one: Finding) -> str:
    return digest([reader, message, file, at, votes, one])


class _LocalClaims(NamedTuple):
    project: str
    folder: str
    claims: dict[tuple[str, str], set[str]]
    numbers: set[str]

    def reported(self, path: str, word: Word) -> set[str]:
        claimed: set[str] = set()
        for spelling in {path, word.path}:
            claimed.update(self.claims.get((word.weight, f"{spelling}:{word.line} {word.what}"), ()))
        return claimed


def _original_answers(orders: Mapping[tuple[str, str], readings.Reading], local: Mapping[str, _LocalClaims]) -> dict[str, set[tuple[str, str, str | None]]]:
    from harness_core import review_archive, review_evidence

    titles = defaultdict[str, set[tuple[str, str, str | None]]](set)
    for row in review_evidence.returned({reader for reader, _ in orders}):
        turn = review_archive.Turn(*row)
        if not turn.prompt or not turn.answer or not turn.title or not turn.project or not turn.message or turn.status != "completed":
            continue
        order = orders.get((turn.thread, readings.marked(turn.prompt)))
        if not order or order.target.get("projectId", turn.project) != turn.project:
            continue
        votes = [hit.groups() for _, hit in readings.verdict_lines(turn.answer)[1]]
        if votes != [(order.id, order.state.upper(), order.tip)] or readings.seconds(turn.started) != order.began:
            continue
        try:
            if not turn.bound(order):
                continue
            final = json.loads(turn.final)
            at = readings.seconds(final["createdAt"])
            if (final["id"], final["threadId"], final["runId"], final["role"], final["streaming"]) != (turn.message, turn.thread, turn.run, "assistant", False):
                continue
        except KeyError, TypeError, ValueError:
            continue
        if not order.began <= at <= min(order.ended, readings.seconds(turn.ended)):
            continue
        claims = local.get(order.id) if order.writer[0] == order.reader[0] else None
        folder = ""
        if claims and claims.project:
            if claims.project != turn.project:
                continue
            folder = review_evidence._local(turn.prompt, order.tip, claims.folder)  # pyright: ignore[reportPrivateUsage]
        title = threads.one_line(turn.title, 80)
        for one in older_read.parse(turn.answer, reading=order).faults:
            if one.piece is None:
                continue
            key = _report_id(order.reader, turn.message, "", at, [(order.id, order.tip)], one)
            path = review_evidence.relative(one.path, (turn.root, turn.folder, folder)) if claims else one.path
            titles[key].add((turn.project, title, path))
    return titles


def _restore_receipts(
    state: Path,
    world: desk.World,
    orders: Mapping[int, readings.Reading],
    placed: list[Word],
    reports: Sequence[tuple[str, str]],
    receipts: Row | None,
    now: float,
) -> set[int]:
    from harness_core import review_evidence

    if not orders:
        return set()
    local = _recorded(state, world, orders)
    saved: Row = older.kept(state, "read")["read"].get("said", {}) if receipts is None else receipts
    legacy = {key: at for key, at in saved.items() if ":" not in key and now - at < KEPT_S}
    missing: dict[int, tuple[str, str]] = {}
    for n, order in orders.items():
        word = placed[n]
        blank = older.number("", word.piece, word.what)
        accepted = ""
        if order.writer[0] == world.here:
            record = local.get(order.id)
            if not record:
                continue
            path = reports[n][1]
            claims = record.reported(path, word)
            if len(claims) > 1:
                continue
            number = next(iter(claims), "")
            if number and _known_number(world, order, word, blank, number):
                if path == word.path:
                    placed[n] = word._replace(id=number)
                    continue
                accepted = number
        if order.reader[0] != world.here or report_key(word.id, word.who, word.base, word.piece, word.group) in legacy:
            continue
        if accepted or legacy and (word.id == blank or report_key(blank, word.who, word.base, word.piece, word.group) in legacy):
            missing[n] = blank, accepted
    if not missing:
        return set()
    try:
        titles = _original_answers({(orders[n].reader[1], orders[n].id): orders[n] for n in missing}, local)
        if not titles:
            return set()
        projects = review_evidence.projects_here(state)
    except readings.broken():
        return set(missing)
    retry: set[int] = set()
    for n, (blank, accepted) in missing.items():
        key, source = reports[n]
        names = titles.get(key)
        if not names or len(names) != 1:
            continue
        word = placed[n]
        project, name, path = next(iter(names))
        named = older.number(name, word.piece, word.what)
        if word.id not in (blank, named):
            continue
        order = orders[n]
        if order.writer[0] == world.here:
            record = local[order.id]
            if path != word.path or record.reported(source, word) != record.numbers & {blank, named}:
                continue
        number = named if word.id == blank else blank
        if accepted != number and legacy.get(report_key(number, word.who, word.base, word.piece, word.group), 0) < word.at:
            continue
        if (project, word.repo) in projects:
            placed[n] = word._replace(id=number)
        else:
            retry.add(n)
    return retry


def _recorded(state: Path, world: desk.World, orders: Mapping[int, readings.Reading]) -> dict[str, _LocalClaims]:
    wanted = {order.id: order for order in orders.values() if order.writer[0] == world.here}
    if not wanted:
        return {}
    active: dict[str, _LocalClaims] = {}
    with migration_view.opened(readings.store(state)) as db:
        if not db or db.execute("SELECT count(*) FROM sqlite_schema WHERE name IN ('reading_findings','reading_hands')").fetchone()[0] != 2:
            return {}
        query = f"""SELECT r.id, f.weight, f.what, f.number, h.about ->> '$.project', h.about ->> '$.piece.folder',
                           r.thread, r.reader, r.repo, r.base, r.tip, r.began, r.ended, r.state,
                           r.unit, r.lead, coalesce(h.about ->> '$.ticket', ''), {readings.FORM_SQL}
                      FROM json_each(?) k CROSS JOIN readings r ON r.id=k.value
                      CROSS JOIN reading_hands h ON h.thread=r.thread AND h.tip=r.tip
                      LEFT JOIN reading_findings f ON f.reading=r.id AND f.at=r.ended AND f.repo=r.repo AND f.tip=r.tip AND f.writer=r.thread AND f.reader=r.reader
                     WHERE NOT r.halted AND json_valid(h.about) AND h.unit=r.unit AND h.lead=r.lead AND h.about ->> '$.piece.repo'=r.repo
                       AND h.about ->> '$.piece.base'=r.base AND h.about ->> '$.piece.tip'=r.tip"""
        for id_, weight, what, number, project, folder, *fields in db.execute(query, (json.dumps(list(wanted)),)):
            order = wanted[id_]
            if fields == [
                order.writer[1],
                neighbours_list.join(order.reader),
                order.repo,
                order.base,
                order.tip,
                order.began,
                order.ended,
                order.state,
                order.unit,
                neighbours_list.join(order.lead),
                order.ticket,
                order.form,
            ]:
                if id_ not in active:
                    active[id_] = _LocalClaims(project or "", folder or "", {}, set())
                if number:
                    active[id_].claims.setdefault((weight, what), set()).add(number)
                    active[id_].numbers.add(number)
    return active


def _pending_reports(
    state: Path,
    pending: Row,
    world: desk.World,
    repos: Mapping[str, Path],
    orders: Mapping[tuple[str, str], readings.Reading],
    copies: Counter[tuple[str, str]],
    linked: Mapping[str, older_linked.CollectionOrder],
    receipts: Row | None,
    now: float,
) -> list[Word]:
    reports: list[tuple[str, str]] = []
    rows: list[tuple[Word, Finding, list[str]]] = []
    projects: dict[Path, str | None] = {}
    same_day: dict[int, readings.Reading] = {}
    deferred: defaultdict[str, list[Finding]] = defaultdict(list)
    for report in pending.values():
        if source := report.get("source"):
            deferred[source].append(Finding(*report["finding"]))
    accepted: dict[str, set[Finding]] = {}
    for key, report in pending.items():
        vote = report["id"], report["tip"]
        order = orders.get(vote)
        if not order or copies[vote] != 1 or not order.repo or not all(order.reader) or order.state == readings.VOID:
            continue
        one = Finding(*report["finding"])
        who = neighbours.address(report["reader"])
        seen = order.tip if one.piece is not None else order.base
        if world.now(order.reader) != world.now(who) or not seen.startswith(one.base):
            continue
        original = _original(order)
        if report.get("original", original) != original or report.get("repo", order.repo) != order.repo:
            continue
        collector = linked.get(order.id)
        if collector and collector.direct and collector.matches(order) and one.piece is None and who == order.reader and report.get("own"):
            continue
        report.update(original=original, repo=order.repo, matched=True)
        if source := report.get("source"):
            if order.form == readings.REPRODUCE_FORM and one.piece is None:
                if "accepted" not in report:
                    if source not in accepted:
                        items = (item for item in deferred[source] if item.piece is None)
                        accepted[source] = set(older_read.reproductions(items, order.base, []))
                    report["accepted"] = one in accepted[source]
                if not report["accepted"]:
                    continue
            else:
                short = readings.short_order(order.form, "") if order.form else report["short"]
                if short is None or not one.out and not readings.real(short, f"{one.what} {one.day}", True):
                    continue
        if order.repo not in repos:
            continue
        root = repos[order.repo]
        if root not in projects:
            projects[root] = None
            with suppress(HarnessError, OSError, ValueError):
                projects[root] = colophon_tickets.discover_project(root)[0]
        configured = projects[root]
        if configured is None or configured and order.ticket and order.ticket.partition("-")[0] != configured:
            continue
        project = report.get("project", "")
        if one.piece is not None and not project:
            names = _titles(world, order.reader, order.repo)
            if len(names) == 1:
                project = names.pop()
        word = _word(one, report["at"], seen, report["by"], who)._replace(
            piece=piece_of(one, order), project=project, group=report["group"], cause=report["cause"], ticket=report["ticket"], told=True
        )
        if one.piece is not None and configured:
            same_day[len(rows)] = order
        reports.append((key, one.path))
        rows.append((word, one, [order.repo]))
    found: list[Word] = []
    placed = _placed(rows, repos, verified=projects)
    bound = {n: order for n, order in same_day.items() if order.writer not in world.queue_held and _bound(order, placed[n])}
    retry = _restore_receipts(state, world, bound, placed, reports, receipts, now)
    current = older.repositories(state) if placed else {}
    for n, ((key, _), word) in enumerate(zip(reports, placed, strict=True)):
        if n in retry:
            continue
        one = rows[n][1]
        if one.piece is not None and one.base and word.checked_base != pending[key]["tip"]:
            continue
        if word.repo == pending[key]["repo"] and current.get(word.repo) == repos[word.repo]:
            found.append(word)
            del pending[key]
    return found


def take(
    state: Path, world: desk.World, texts: Sequence[Said], now: float, *, automatic: bool = False, pending: Row | None = None, receipts: Row | None = None
) -> tuple[list[Word], list[tuple[Said, str]]]:
    from harness_core import older_linked

    if not texts and not pending:
        return [], []
    pending = {} if pending is None else pending
    original = older.repositories(state)
    repos = original.copy()
    votes_by_text = [[(hit[1], hit[3]) for _, hit in readings.verdict_lines(said.text)[1]] for said in texts]
    tips = {report["tip"] for report in pending.values()}
    if automatic:
        tips.update(tip for votes in votes_by_text for _, tip in votes)
    known = readings.known(state, world, now, tips).readings
    latest = {world.now(one.reader): one for one in sorted(known, key=lambda one: one.at)}
    asked = {one.id: one for one in known}
    copies = Counter((one.id, one.tip) for one in known)
    by_base = Counter((world.now(one.reader), one.base) for one in known)
    orders = {(one.id, one.tip): one for one in known}
    ids = {votes[0][0] for votes in votes_by_text if len(votes) == 1}
    ids.update(report["id"] for report in pending.values() if report.get("own"))
    linked = older_linked.received(state, world.here, ids) if automatic else {}
    roots: dict[str, dict[str, Path]] = {}
    rows: list[tuple[Word, Finding, list[str]]] = []
    wrong: list[tuple[Said, str]] = []
    for said, votes in sorted(zip(texts, votes_by_text, strict=True), key=lambda pair: pair[0].at):
        own = not said.file and said.thread == said.reader[1]
        reader, answers = world.now(said.reader), bool(_ANSWERS.search(said.text))
        assigned = orders.get(votes[-1]) if votes else latest.get(reader)
        reading = assigned if assigned and world.now(assigned.reader) == reader else latest.get(reader)
        reference = assigned or (asked.get(votes[-1][0]) if votes else None)
        if reference and reference.form == readings.REPRODUCE_FORM:
            if len(votes) != 1 or copies[votes[0]] != 1 or reading is not assigned or not assigned:
                assigned = reference._replace(form=readings.SHORT_FORM)
        collector = linked.get(votes[0][0]) if own and len(votes) == 1 and reader == said.reader else None
        if collector and (
            collector.reader != neighbours_list.join(reader) or collector.tip != votes[0][1] or reference and (not assigned or not collector.matches(assigned))
        ):
            collector = None
        awaiting = (
            automatic
            and len(votes) == 1
            and not collector
            and (not assigned or assigned is not reading or copies[votes[0]] != 1 or readings.short_order(assigned.form, "") is None)
        )
        report = older_read.parse(
            said.text,
            bool(said.file) and not answers,
            own,
            reading=None if awaiting else assigned,
            manual=bool(said.file and not said.thread),
            reproduce_on=collector.base if collector else None,
            awaiting_order=awaiting,
        )
        if said.file or answers or reader in latest:
            wrong += [(said, why) for why in report.wrong]
        if own and answers and (lines := read_words.odd(said.text)):
            row = threads.one_line(said.text.split("\n")[lines[0] - 1], 90)
            shown = f": “{row}”" if older_read.safe(row) else ""
            wrong.append(
                (
                    said,
                    f"Line {', '.join(map(str, lines[:5]))} looks like a READY line and has another form, so nobody counts it{shown}. It is `<piece> READY yes|no <every commit with 40 characters, or BASE..TIP>`.",
                )
            )
        faults = [one for one in report.faults if (reading or awaiting or not one.out) and not (collector and one.piece is None)]
        if not faults:
            continue
        options = [repo for repo in world.repos.get(reader, ()) if repo in repos]
        ordered = automatic and bool(votes or reading)
        if said.root and not options and not ordered:
            if said.root not in roots:
                roots[said.root] = places_trip.repositories(paths.resolve(), Path(said.root))
            repos |= roots[said.root]
            options = [*roots[said.root]]
        title = desk.unit_of(world.titles.get(reader, ("", 0))[0]) or "a reader that has finished"
        name = f"{title}, {clock(said.at)}" + f", {Path(said.file).name}" * bool(said.file)
        project = world.projects.get(reader, "")
        head = report.head or older_read.Heading("")
        ends = [word.ids[-1].rpartition("..")[2] for word in read_words.said(said.text, own) if word.ids]
        for one in faults:
            if ordered:
                vote = votes[0] if len(votes) == 1 else ("", "")
                if not votes and reading and one.base and reading.base == one.base and by_base[reader, one.base] == 1:
                    vote = reading.id, reading.tip
                key = _report_id(said.reader, said.id, said.file, said.at, votes, one)
                item: Row = {
                    "id": vote[0],
                    "tip": vote[1],
                    "references": votes,
                    "reader": neighbours_list.join(said.reader),
                    "at": said.at,
                    "by": name,
                    "finding": one,
                    "project": project if reference and reference.repo in world.repos.get(reader, ()) else "",
                    "group": head.name,
                    "cause": head.cause,
                    "ticket": head.ticket,
                }
                if reference and reference.repo:
                    item.update(repo=reference.repo, original=_original(reference))
                if own and len(votes) == 1 and one.piece is None:
                    item["own"] = True
                if awaiting:
                    item.update(source=digest([said.reader, said.id, said.file, said.at, votes]), short=readings.short_order("", said.text))
                pending.setdefault(key, item)
                continue
            work = reading if reading and reading.base.startswith(one.base) else None
            seen = (work.tip if work else [*ends, ""][0]) if one.piece is not None else work.base if work else ""
            word = _word(one, said.at, seen, name, said.reader)._replace(
                piece=piece_of(one, reading),
                project=project,
                group=head.name,
                cause=head.cause,
                ticket=head.ticket,
                told=any(id_ in asked for id_, _ in votes),
            )
            rows.append((word, one, [work.repo] if work and work.repo in repos else options))
    return _placed(rows, repos) + _pending_reports(state, pending, world, original, orders, copies, linked, receipts, now), wrong


def _placed(
    rows: Sequence[tuple[Word, Finding, list[str]]],
    repos: Mapping[str, Path],
    *,
    verified: Mapping[Path, str | None] | None = None,
    reviewed: Mapping[int, str] | None = None,
) -> list[Word]:
    reviewed = reviewed or {}
    by = defaultdict[str, list[int]](list)
    for n, (word, _, options) in enumerate(rows):
        for repo in options if word.path else ():
            by[repo].append(n)
    found: dict[int, tuple[bool, str, str, str, str]] = {}
    for repo, its in by.items():
        with suppress(HarnessError, OSError):
            root = repos[repo]
            tip = older_git.version(root).tip if any(n not in reviewed for n in its) else ""
            bases = sorted({rev for n in its for rev in (rows[n][0].base, reviewed.get(n, "")) if rev})
            full = dict(zip(bases, who_has.commits_of(root, bases), strict=True)) if bases else {}
            names = {full.get(rows[n][0].base, "") for n in its if n not in reviewed}
            there = {rev: {*older_git.names(root, rev)} for rev in {*names, tip} - {""}}
            spots: dict[int, older_git.At] = {}
            for n in its:
                word = rows[n][0]
                if verified is not None and not full.get(word.base):
                    continue
                if n in reviewed:
                    if full.get(reviewed[n]) == reviewed[n] and full.get(word.base) == word.base:
                        spots[n] = word.base, word.path
                    continue
                revs = [rev for rev in dict.fromkeys((full.get(word.base, ""), tip)) if rev]
                hits = ((rev, older_git.named(word.path, there[rev])) for rev in revs)
                if hit := next((hit for hit in hits if hit[1]), None):
                    spots[n] = hit
            read = older_git.contents(root, spots.values())
            for n, (rev, path) in spots.items():
                exact = rev == full.get(rows[n][0].base)
                if n not in found or (exact and not found[n][0]):
                    file = read.get((rev, path))
                    if n in reviewed and (not file or not 0 < rows[n][0].line <= len(file.text)):
                        continue
                    place = file.where(rows[n][0].line) if file else ""
                    found[n] = exact, repo, path, place, full.get(rows[n][0].base) or rows[n][0].base
    words_: list[Word] = []
    projects: dict[Path, str] = {}
    for n, (word, one, options) in enumerate(rows):
        only = options[0] if len(options) == 1 else ""
        exact, repo, path, place, base = found.get(n) or (False, "" if word.path else only, word.path, "", word.base)
        root = repos.get(repo)
        home = root or repos.get(only)
        if home and home not in projects:
            projects[home] = (verified[home] or "") if verified is not None else older.project(home)
        said = projects[home] if home else ""
        checked = base if exact and older_git.COMMIT.fullmatch(word.base) and base.startswith(word.base) and repository.OID.fullmatch(base) else ""
        placed = word._replace(
            repo=repo,
            name=root.name if root else "",
            path=path,
            place=place,
            base=base,
            checked_base=checked,
            abbreviation=word.base if checked and word.base != checked else "",
            project=said or word.project,
        )
        if one.piece is not None:
            number = older.number(word.project, word.piece, word.what)
        else:
            number = older.number(repo, path, place or word.line, word.what)
        words_.append(placed._replace(id=number))
    if len({bool(word.project) for word, one, _ in rows if one.piece is not None}) > 1:
        for n, (number, _) in _identities(words_).items():
            words_[n] = words_[n]._replace(id=number)
    return words_


def clock(at: float) -> str:
    from datetime import datetime

    return datetime.fromtimestamp(at, words.zone()).strftime("%d %b %H:%M")


def named(state: Path, world: desk.World, now: float) -> Row:
    before: Row = older.kept(state, "live")["live"].get("at", {})
    at: Row = {}
    for repo, root in older.repositories(state).items():
        with suppress(HarnessError, OSError, ValueError):
            if tip := running.of(state, root).tip:
                had = before.get(repo) or [""]
                at[repo] = had if had[0] == tip else [tip, older_git.repairs(root, tip, now)]
    its = {id_: commit for _, found in at.values() for id_, commit in found.items()}
    open_ = {number for one in older.open_(state, world) for number in one.numbers}
    return {"at": at, "of": {id_: its[id_] for id_ in its.keys() & open_}}
