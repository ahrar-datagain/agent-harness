"""What this machine has to say of known faults: what its readers have said, looked up once in Git, and which repairs its Git has.

What a reader names is never dropped. If nobody finds the place, the fault still gets its line, with the place as the reader wrote it."""

import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Final

from harness_core import (
    desk,
    files,
    live,
    migration_view,
    neighbours_list,
    older,
    older_git,
    older_read,
    older_told,
    paths,
    places_trip,
    read_words,
    readings,
    threads,
    waiting,
    who_has,
    who_hears,
    words,
)
from harness_core.errors import HarnessError
from harness_core.leak import repository
from harness_core.neighbours_list import digest
from harness_core.older import FOUND, GONE, MENDED, NO, WAS, Row, Word
from harness_core.older_read import Finding, Said

MARKS: Final = (f"## {readings.OLDER}", f"## {readings.SAME_DAY}", "READY ", ".md")
KEPT_S: Final = 30 * 86_400
_READY_S: Final = 300
"""So often the branches are asked for new repairs. A new live version is asked at once."""
_ANSWERS: Final = re.compile(
    r"(?m)^(?:.{0,40}\bIS IT THAT\W+(?:yes|no|nobody|part)\b|\W*VERDICT \w+ (?:GO|FIX) [0-9a-f]{40,64}\b)"
)
"""What only an answer has. An order shows the same headings, but as an example."""
_VERDICT: Final = re.compile(r"(?m)^\W*VERDICT (\w+) (?:GO|FIX) [0-9a-f]{40,64}\b")


def look(state: Path, world: desk.World, now: float) -> None:
    files.ensure_private_dir(older.store(state).parent, base=state)
    at = older.store(state).with_suffix(".lock")
    with files.exclusive_lock(at, timeout_s=0), repository.within(30):
        read: Row = older.kept(state, "read")["read"]
        new: list[Word] = []
        if "cursor" not in read:
            new, read["from"] = hands_over(state, read, now), now
        its = older.parts(state, world)
        read["beside"] = "had" not in its[by]["board"] if (by := older.writer(state, world)) else False  # fmt: skip
        if now - read.get("from", now) > KEPT_S / 2 and not read["beside"]:
            for one in ("older/older.sqlite3", "older/board.sqlite3", "same-day/points.sqlite3"):  # fmt: skip
                (state / one).unlink(missing_ok=True)
        said, read["cursor"] = older_read.messages(world.here, read["cursor"], now, MARKS)  # fmt: skip
        texts = [one for one in said if not one.first]
        pages, _ = older_read.pages(read.setdefault("pages", {}), said, world.here, now)
        # A page can lie anywhere, so it belongs to the project of whoever wrote it.
        roots = {one.reader: one.root for one in said if one.root}
        # Of a page that was there before anybody here looked nobody knows how old its lines are.
        texts += [Said(one.who, one.at, "", one.text, roots.get(one.who) or str(Path(one.path).parent), one.path, thread=one.who[1]) for one in pages if one.since is None and _ANSWERS.search(one.text)]  # fmt: skip
        found, odd = take(state, world, texts, now)
        new += _fresh(read, found, now)
        _odd(state, world, read, odd, now)
        mends = repairs(state, world, now)
        had = older.over(state, world, mends, now)
        with migration_view.writing(state, older.store(state), 1) as db:
            out: Row = migration_view.kept(db, "out").get("out", {})
            out |= {digest(older.short(word)): older.short(word) for word in new}
            out = {key: word for key, word in out.items() if key not in had}
            neighbours_list.keep(db, now, out=out, read=read, mends=mends)
    older_told.places(state, world)


def _odd(state: Path, world: desk.World, read: Row, odd: Sequence[tuple[Said, str]], now: float) -> None:  # fmt: skip
    """What nobody can take goes back to its reader. If that one has ended, it lies for a week with whoever leads the project in which
    they have read, and says whose it is, where it stands and what."""
    if read.pop("late", None):
        # Until 27 December 2026 all of them were one line, with whoever leads the harness.
        who_hears.matter(state, "faults:reports", "", "")
    told: Row = read.setdefault("wrong", {})
    for key in [key for key, row in told.items() if now - row[0] > 7 * 86_400]:
        who_hears.matter(state, f"faults:report:{key}", "", "")
        del told[key]
    for one, why in odd:
        if (key := digest([one.reader, why])) in told:
            continue
        told[key] = [now]
        if older_told.sends(state, world, one.reader, key, f"{why} Write it again in its form, under the same heading.", now):  # fmt: skip
            continue
        title = world.titles.get(world.now(one.reader), ("", 0))[0]
        with suppress(HarnessError):
            title = title or waiting.titles([one.reader[1]]).get(one.reader[1], "")
        text = f"“{desk.unit_of(title) or 'A reader'}” has ended, and nobody could take this out of its {one.file or 'answer'} of {clock(one.at)}: {why}"  # fmt: skip
        who_hears.matter(state, f"faults:report:{key}", "FAULTS", text[: desk.LETTERS], folder=Path(one.root) if one.root else None)  # fmt: skip


def _fresh(read: Row, found: Collection[Word], now: float) -> list[Word]:
    """Each fault once for each reader and version. The same answer often goes to several, or stands in a page as well."""
    known: Row = {key: at for key, at in read.get("said", {}).items() if now - at < KEPT_S}  # fmt: skip
    read["said"] = known
    new: list[Word] = []
    for word in found:
        key = digest([word.kind, word.id, word.piece, word.who, word.base, word.group])
        if key not in known:
            known[key] = now
            new.append(word)
    return new


# ---- Out of a text -------------------------------------------------------------------------------------------------------


def take(state: Path, world: desk.World, texts: Sequence[Said], now: float) -> tuple[list[Word], list[tuple[Said, str]]]:  # fmt: skip
    """The words of these texts, each fault with its place in Git, and what can't be taken."""
    if not texts:
        return [], []
    repos = older.repositories(state)
    readers: dict[threads.Address, readings.Reading] = {}
    known = readings.known(state, world, now).readings
    for one in sorted(known, key=lambda one: one.at):
        readers[world.now(one.reader)] = one
    asked = {one.id for one in known}
    roots: dict[str, dict[str, Path]] = {}
    rows: list[tuple[Word, Finding, list[str]]] = []
    wrong: list[tuple[Said, str]] = []
    for said in sorted(texts, key=lambda one: one.at):
        own = not said.file and said.thread == said.reader[1]
        reader, answers = world.now(said.reader), bool(_ANSWERS.search(said.text))
        report = older_read.parse(said.text, bool(said.file) and not answers, own)
        if said.file or answers or reader in readers:
            # Whoever orders a report or passes it on has not written it.
            wrong += [(said, why) for why in report.wrong]
        if own and answers and (lines := read_words.odd(said.text)):
            row = threads.one_line(said.text.split("\n")[lines[0] - 1], 90)
            shown = f": “{row}”" if older_read.safe(row) else ""
            wrong.append((said, f"Line {', '.join(map(str, lines[:5]))} looks like a READY line and has another form, so nobody counts it{shown}. It is `<piece> READY yes|no <every commit with 40 characters, or BASE..TIP>`."))  # fmt: skip
        if not report.faults:
            continue
        reading = readers.get(reader)
        options = [repo for repo in world.repos.get(reader, ()) if repo in repos]
        if said.root and not options:
            if said.root not in roots:
                # harness: allow-loop-io once for each folder, for a reader that isn't open any more or a file
                roots[said.root] = places_trip.repositories(paths.resolve(), Path(said.root))  # fmt: skip
            repos |= roots[said.root]
            options = [*roots[said.root]]
        title = desk.unit_of(world.titles.get(reader, ("", 0))[0]) or "a reader that has finished"  # fmt: skip
        name = f"{title}, {clock(said.at)}" + f", {Path(said.file).name}" * bool(said.file)  # fmt: skip
        project = world.projects.get(reader, "")
        head = report.head or older_read.Heading("")
        ends = [word.ids[-1].rpartition("..")[2] for word in read_words.said(said.text, own) if word.ids]  # fmt: skip
        for one in report.faults:
            work = reading if reading and reading.base.startswith(one.base) else None
            # What is due the same day was seen in the piece itself, and the rest in the version from which that began.
            seen = (work.tip if work else [*ends, ""][0]) if one.piece is not None else work.base if work else ""  # fmt: skip
            word = Word(
                GONE if one.weight == older_read.GONE else FOUND,
                said.at,
                weight=one.weight if one.weight in older.WEIGHTS else "MEDIUM",
                what=one.what[:3000],
                path=one.path,
                line=one.line,
                also=one.also[:600],
                day=one.day[:1200],
                came=one.came,
                piece="" if one.piece is None else one.piece or (reading.unit if reading else "") or older.NAMELESS,
                known=one.known[:600],
                commit=one.mended,
                base=one.base or seen,
                by=f"{name} ({one.source})" if one.source else name,
                who=[*said.reader],
                project=project,
                group=head.name,
                cause=head.cause,
                ticket=head.ticket,
                told=any(id_ in asked for id_ in _VERDICT.findall(said.text)),
            )  # fmt: skip
            rows.append((word, one, [work.repo] if work and work.repo in repos else options))  # fmt: skip
    return _placed(rows, repos), wrong


def _placed(rows: Sequence[tuple[Word, Finding, list[str]]], repos: Mapping[str, Path]) -> list[Word]:  # fmt: skip
    """Look up all the places together. The version that the reader names goes before the live one."""
    by = defaultdict[str, list[int]](list)
    for n, (word, _, options) in enumerate(rows):
        for repo in options if word.path else ():
            by[repo].append(n)
    found: dict[int, tuple[bool, str, str, str, str]] = {}
    for repo, its in by.items():
        with suppress(HarnessError, OSError):
            root = repos[repo]
            tip = older_git.version(root).tip
            bases = sorted({rows[n][0].base for n in its} - {""})
            full = dict(zip(bases, who_has.commits_of(root, bases), strict=True)) if bases else {}  # fmt: skip
            # harness: allow-loop-io once for each version that readers have named, seldom more than two
            there = {rev: {*older_git.names(root, rev)} for rev in {*full.values(), tip} - {""}}  # fmt: skip
            spots: dict[int, older_git.At] = {}
            for n in its:
                word = rows[n][0]
                revs = [rev for rev in dict.fromkeys((full.get(word.base, ""), tip)) if rev]  # fmt: skip
                hits = ((rev, older_git.named(word.path, there[rev])) for rev in revs)
                if hit := next((hit for hit in hits if hit[1]), None):
                    spots[n] = hit
            read = older_git.contents(root, spots.values())
            for n, (rev, path) in spots.items():
                exact = rev == full.get(rows[n][0].base)
                if n not in found or (exact and not found[n][0]):
                    file = read.get((rev, path))
                    place = file.where(rows[n][0].line) if file else ""
                    found[n] = exact, repo, path, place, full.get(rows[n][0].base) or rows[n][0].base  # fmt: skip
    words_: list[Word] = []
    for n, (word, one, options) in enumerate(rows):
        _, repo, path, place, base = found.get(n) or (False, options[0] if len(options) == 1 else "", word.path, "", word.base)  # fmt: skip
        if one.piece is not None:
            id_ = older.number(word.project, word.piece, word.what)
        else:
            id_ = older.number(repo, path, place or word.line, word.what)
        root = repos.get(repo)
        said = older.project(root) if root else ""
        words_.append(word._replace(id=id_, repo=repo, name=root.name if root else "", path=path, place=place, base=base, project=said or word.project))  # fmt: skip
    return words_


def clock(at: float) -> str:
    from datetime import datetime

    return datetime.fromtimestamp(at, words.zone()).strftime("%d %b %H:%M")


# ---- Out of Git ----------------------------------------------------------------------------------------------------------


def repairs(state: Path, world: desk.World, now: float) -> Row:
    """For each open fault whose repository is here: its repair, and whether that is live. Nothing is asked twice of one version."""
    before: Row = older.kept(state, "mends")["mends"]
    known: Row = before.get("repos", {})
    by = defaultdict[str, dict[str, str]](dict)
    for one in older.open_(state, world):
        by[one.repo] |= {one.id: one.commit, **dict.fromkeys(one.ids.split(", ") if one.ids else (), "")}  # fmt: skip
    of: Row = {}
    asked: Row = {}
    for repo, root in older.repositories(state).items():
        last: Row = known.get(repo, {})
        if not (faults := by.get(repo, {})) and not last:
            continue
        try:
            sees, seen = _seen(state, root)
            sign, asks = older_git.sign(root), digest([seen, *sorted(faults.items())])
            if last.get("sign") != [*sign] or last.get("asks") != asks:
                version = older_git.version(root)
                version = version._replace(tip=seen or version.tip)
                if last.get("tip") != version.tip or last.get("asks") != asks or now - last.get("at", 0) >= _READY_S:  # fmt: skip
                    same: dict[str, str] = last.get("checked", {}) if last.get("tip") == version.tip else {}  # fmt: skip
                    # harness: allow-loop-io a few questions for each repository with an open fault, and only if it has changed
                    its = older_git.repairs(root, version, faults, same, now)
                    of_ = {id_: [commit, int(there and sees)] for id_, (commit, there) in its.of.items()}  # fmt: skip
                    last = {"sign": [*sign], "asks": asks, "tip": version.tip, "at": now, "checked": its.checked, "of": of_, "back": its.back}  # fmt: skip
        except HarnessError, OSError, ValueError:
            # What is broken here takes nothing from the others, and is asked again.
            last = {**last, "sign": None}
        asked[repo] = last
        of |= {id_: its for id_, its in last.get("of", {}).items() if id_ in faults}  # fmt: skip
    return {"of": of, "back": sorted({one for last in asked.values() for one in last.get("back", ())}), "repos": asked}  # fmt: skip


def _seen(state: Path, root: Path) -> tuple[bool, str]:
    """Whether this machine can say that something is live, and the version that it has seen running, where the project says how to see
    one. Elsewhere what stands on the live line is live."""
    if not (how := live.plan(root)).seen:
        return True, ""
    its = live.seen_running(state, root)
    return bool(its) or live.mine(paths.resolve(), how), its[-1][0] if its else ""


# ---- From the version before ----------------------------------------------------------------------------------------------


def hands_over(state: Path, read: Row, now: float) -> list[Word]:
    """Once, when a machine gets this version: what its old store holds goes out as words, by the same numbers. What stands on a ticket
    already is found there, so nothing comes twice. The reading goes on from where the old one stopped."""
    old = state / "older" / "older.sqlite3"
    read["cursor"] = {"at": now - 86_400}
    found: list[Word] = []
    names = {repo: (root.name, older.project(root)) for repo, root in older.repositories(state).items()}  # fmt: skip
    with migration_view.opened(old, 1) as db:
        if db:
            with suppress(sqlite3.Error):
                kept = migration_view.kept(db, "older").get("older", {})
                read["cursor"] = kept.get("cursor") or read["cursor"]
                groups = {id_: json.loads(row) for id_, row in db.execute("SELECT id, fields FROM older_groups")}  # fmt: skip
                for id_, row in db.execute("SELECT id, fields FROM older"):
                    said = {name: value for name, (_, value) in json.loads(row).items()}
                    found += _was(id_, said, groups, names, now)
    with migration_view.opened(state / "same-day" / "points.sqlite3", 1) as db:
        points: dict[str, Row] = migration_view.kept(db, "read").get("read", {}).get("points", {}) if db else {}  # fmt: skip
    rows: list[tuple[Word, Finding, list[str]]] = []
    for one in points.values():
        said = (
            f"## {readings.SAME_DAY}\n- {one['weight']}: {one['piece']}: {one['what']}"
        )
        for its in older_read.parse(said).faults if not one["gone"] else ():
            word = Word(WAS, one["at"], weight=one["weight"], what=its.what, path=its.path, line=its.line, day=its.day, piece=one["piece"], by=one["source"], who=one["reader"], project=one["project"], told=True)  # fmt: skip
            rows.append((word, its, [*names]))
    return found + _placed(rows, older.repositories(state))


def _was(id_: str, said: Row, groups: Row, names: Mapping[str, tuple[str, str]], now: float) -> list[Word]:  # fmt: skip
    """One record of the old store. A machine that hadn't found the fault itself has only what it changed about it."""
    found: list[Word] = []
    at = said.get("over") or said.get("at") or now
    if "what" in said and said.get("state") not in ("closed", "not"):
        ticket = groups.get(said.get("group", ""), {}).get("ticket", (0, ""))[1]
        by = f"{said.get('unit') or 'a reader'}, {clock(said['at'])}" + f" ({said['source']})" * bool(said.get("source"))  # fmt: skip
        name, project = names.get(said["repo"], ("", ""))
        found.append(Word(WAS, said["at"], id_, said["weight"], said["what"], said["repo"], name, said["path"], said["line"], said.get("place", ""), said.get("also", ""), said.get("day", ""), said.get("came", ""), known=said.get("repair", ""), base=said.get("base", ""), by=by, who=said["reader"], project=project, ticket=ticket, told=True))  # fmt: skip
    if said.get("state") == "not":
        found.append(Word(NO, at, id_, what=said.get("why", "") or "nobody has said why"))  # fmt: skip
    elif said.get("commit"):
        found.append(Word(MENDED, at, id_, commit=said["commit"]))
    return found
