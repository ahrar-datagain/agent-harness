import re
import time
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Final

from harness_core import (
    colophon_tickets,
    desk,
    files,
    migration_view,
    neighbours,
    neighbours_list,
    older,
    older_git,
    older_linked,
    older_read,
    older_told,
    paths,
    places_trip,
    read_words,
    readings,
    review_evidence,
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

MARKS: Final = (
    *(f"## {one}" for one in (readings.OLDER, readings.SAME_DAY, readings.TOO_MUCH)),
    "READY ",
    ".md",
)
KEPT_S: Final = 30 * 86_400
_ANSWERS: Final = re.compile(r"(?m)^(?:.{0,40}\bIS IT THAT\W+(?:yes|no|nobody|part)\b|\W*VERDICT \w+ (?:GO|FIX) [0-9a-f]{40,64}\b)")


def look(state: Path, world: desk.World, now: float) -> None:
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
        found, odd = take(state, world, texts, now, automatic=True, pending=read.setdefault("pending_reports", {}))
        collected, delivered = _collected(state, world)
        _odd(state, world, read, odd, now)
        live = named(state, world, now)
        tickets: dict[str, str] = {}
        had = older.over(state, world, live["of"], now, tickets=tickets)
        new = _fresh(read, [*found, *collected], now, tickets)
        with migration_view.writing(state, older.store(state), 1) as db:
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


def _fresh(read: Row, found: Collection[Word], now: float, tickets: Mapping[str, str] | None = None) -> list[Word]:
    known: Row = {key: at for key, at in read.get("said", {}).items() if now - at < KEPT_S}
    read["said"] = known
    new: list[Word] = []
    for word in found:
        if tickets and not word.verified and older.repaired(word, tickets):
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


def _pending_reports(
    state: Path,
    pending: Row,
    world: desk.World,
    repos: Mapping[str, Path],
    orders: Mapping[tuple[str, str], readings.Reading],
    copies: Counter[tuple[str, str]],
    linked: Mapping[str, older_linked.CollectionOrder],
) -> list[Word]:
    keys: list[str] = []
    rows: list[tuple[Word, Finding, list[str]]] = []
    projects: dict[Path, str | None] = {}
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
        if world.now(order.reader) != world.now(who) or not order.base.startswith(one.base):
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
        seen = order.tip if one.piece is not None else order.base
        word = _word(one, report["at"], seen, report["by"], who)._replace(
            piece=piece_of(one, order), project=report["project"], group=report["group"], cause=report["cause"], ticket=report["ticket"], told=True
        )
        keys.append(key)
        rows.append((word, one, [order.repo]))
    found: list[Word] = []
    placed = _placed(rows, repos, verified=projects)
    current = older.repositories(state) if placed else {}
    for key, word in zip(keys, placed, strict=True):
        if word.repo == pending[key]["repo"] and current.get(word.repo) == repos[word.repo]:
            found.append(word)
            del pending[key]
    return found


def take(
    state: Path, world: desk.World, texts: Sequence[Said], now: float, *, automatic: bool = False, pending: Row | None = None
) -> tuple[list[Word], list[tuple[Said, str]]]:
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
                key = digest([said.reader, said.id, said.file, said.at, votes, one])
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
    return _placed(rows, repos) + _pending_reports(state, pending, world, original, orders, copies, linked), wrong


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
        if one.piece is not None:
            id_ = older.number(word.project, word.piece, word.what)
        else:
            id_ = older.number(repo, path, place or word.line, word.what)
        root = repos.get(repo)
        home = root or repos.get(only)
        if home and home not in projects:
            projects[home] = (verified[home] or "") if verified is not None else older.project(home)
        said = projects[home] if home else ""
        checked = base if exact and older_git.COMMIT.fullmatch(word.base) and base.startswith(word.base) and repository.OID.fullmatch(base) else ""
        words_.append(
            word._replace(
                id=id_,
                repo=repo,
                name=root.name if root else "",
                path=path,
                place=place,
                base=base,
                checked_base=checked,
                abbreviation=word.base if checked and word.base != checked else "",
                project=said or word.project,
            )
        )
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
