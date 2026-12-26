"""What is due the same day: from a reader's report to its writer and into the ticket of its piece, and in the evening to its lead.

A point stands under `## SAME DAY` as `- LOW: 119: what · where · when`. The machine with the report keeps it and tells the writer.
The one that writes older faults into tickets writes these lines too, and says what is still open. It never holds a piece up."""

import os
import re
import time
from collections import defaultdict
from collections.abc import Collection, Mapping
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

from harness_core import (
    colophon_tickets,
    desk,
    leak,
    migration_view,
    neighbours_list,
    neighbours_meet,
    older,
    older_board,
    older_git,
    older_read,
    older_take,
    own_changes,
    paths,
    pieces,
    read_words,
    readings,
    threads,
    who_hears,
    who_made,
    words,
)
from harness_core.errors import HarnessError
from harness_core.leak.review import WorkspaceScan
from harness_core.threads import Address

type Row = dict[str, Any]

HEADING: Final = f"## {readings.SAME_DAY}"
_TODAY: Final = desk.NOTICED + "same-day:"
_EVENING: Final = desk.NOTICED + "day-end:"
_NONE: Final = "due today, in no open ticket yet"
_NAMELESS: Final = "a piece without a name"
_FORMS: Final = {
    "lines": f"under `{HEADING}` it is `- LOW: 119: what · where · when`, or `- GONE: 119: the same words` once it is repaired.",
    "words": "that is no word yet. It is `119 READY yes|no <full ids>`.",
}  # fmt: skip
_POINT: Final = re.compile(r"(CRITICAL|HIGH|MEDIUM|LOW|GONE)\b[\s:*·—–-]*(\S.*)")
# The number of its ticket, or the name of a piece that has none. A point can also begin with "404 for" or "UTF-8: ".
_PIECE: Final = re.compile(
    r"(?:(?:([A-Z][A-Z0-9_]*)-)?(\d+)|([^:·]{2,60}?))[\s*]*:[\s*]*(\S.*)"
)
# A heading, or a point that is about such a line.
_STAYS: Final = re.compile(
    r"\s*#|\s*(?:[-*+]|\d+[.)])\s+\W*(?:CRITICAL|HIGH|MEDIUM|LOW|GONE)\b"
)
_VERDICT: Final = re.compile(r"(?m)^\W*VERDICT (\w+) (?:GO|FIX) ([0-9a-f]{40,64})\b")
# An order shows these words too, but further on in a sentence and without an answer.
_ANSWERS: Final = re.compile(r"(?m)^.{0,40}\bIS IT THAT\W+(?:yes|no|nobody|part)\b")
_DAY: Final = 86_400


def store(state: Path) -> Path:
    return state / "same-day" / "points.sqlite3"


def _kept(state: Path, name: str) -> Row:
    with migration_view.opened(store(state), 0.25) as db:
        return migration_view.kept(db, name).get(name, {}) if db else {}


def _keep(state: Path, now: float, **said: Row) -> None:
    with migration_view.writing(state, store(state), 1) as db:
        neighbours_list.keep(db, now, **said)


def everywhere(state: Path) -> Row:
    """The points of this machine's reports, for the one that writes the tickets."""
    return _kept(state, "read").get("points", {})


def look(state: Path, world: desk.World, now: float) -> None:
    held = _kept(state, "read")
    since = held.setdefault("since", now)
    points, odd, of, full = (held.setdefault(name, {}) for name in ("points", "odd", "of", "full"))  # fmt: skip
    others = _others(world)
    for id_ in points.keys() & others.keys():
        # A reader on another machine has said that it is gone.
        points[id_]["gone"] = max(points[id_]["gone"], others[id_]["gone"])
    said, held["cursor"] = older_read.messages(world.here, held.get("cursor", {"at": since}), now, (HEADING, "READY ", ".md"))  # fmt: skip
    for one in said:
        # A reader can be settled a few seconds after its answer, and then nobody else says where it was and who has asked it.
        its = of.setdefault(one.thread, {"by": None})
        its |= {"at": now, "project": world.projects.get((world.here, one.thread)) or Path(one.root).name}  # fmt: skip
        its["by"] = [*one.reader] if one.first else its["by"]
    pages = older_read.pages(held.setdefault("pages", {}), said, world.here, now)[0]
    pages = [one for one in pages if one.at >= since and _ANSWERS.search(one.text)]
    full |= {one.path: now for one in pages}
    # What has another machine's reader is taken in there, and an answer that names such a page only says once more what is in it.
    answers = [one for one in said if one.reader == (world.here, one.thread) and not one.first and not {os.path.realpath(Path(path).expanduser()) for path in older_read._PAGE.findall(one.text)} & full.keys()]  # fmt: skip  # pyright: ignore[reportPrivateUsage]
    known = {one.id: one for one in readings.known(state, world, now).readings} if pages or answers else {}  # fmt: skip
    texts = [(one.path, "/".join(Path(one.path).parts[-2:]), one.who, one.text) for one in pages]  # fmt: skip
    for one in answers:
        title = desk.unit_of(world.titles.get(one.reader, ("a reader", 0))[0])
        texts.append((one.thread, f"{title} {_clock(one.at)}", one.reader, one.text))
    for key, source, who, text in texts:
        # Whoever asks for a verdict of the harness gets the whole answer with it, so its writer isn't told once more.
        its = next((known[id_] for id_, _ in _VERDICT.findall(text) if id_ in known), None)  # fmt: skip
        if not _ANSWERS.search(text) and (not its or world.now(its.writer) == who):
            continue
        asked = of.get(who[1], {})
        by = [*its.lead] if its and its.lead != desk.NOBODY else asked.get("by")
        about = {"told": bool(its), "unit": its.unit if its else "", "home": world.here, "source": source, "reader": [*who], "by": by, "project": asked.get("project") or world.projects.get(who, ""), "at": now}  # fmt: skip
        (lines, other), unclear = _take(points, others, about, text, key == who[1]), read_words.odd(text)  # fmt: skip
        if key in odd or lines or other or unclear:
            odd[key] = about | {"at": odd.get(key, about)["at"], "who": [], "lines": lines, "words": unclear, "open": other}  # fmt: skip
    _about(state, held, now)
    old = now - 14 * _DAY
    held["points"] = {id_: p for id_, p in points.items() if not p["gone"] or p["gone"] > old}  # fmt: skip
    held["odd"] = {name: one for name, one in odd.items() if one["at"] > old}
    held["full"] = {name: at for name, at in full.items() if at > old}
    held["of"] = {name: one for name, one in of.items() if one["at"] > old}
    _keep(state, now, read=held)
    _tell(state, world, now, held)
    if older_board._writes(state, world):  # pyright: ignore[reportPrivateUsage]
        # Something new and the line of the evening soon, and every hour what somebody has ticked.
        what = neighbours_list.digest([_evening(now), *((id_, bool(p["gone"])) for id_, p in _points(state, world).items())])  # fmt: skip
        before = _kept(state, "begun")
        if now - before.get("at", 0) > (3600 if before.get("what") == what else older_board.LEAST_S):  # fmt: skip
            _keep(state, now, begun={"at": now, "what": what})
            migration_view.away("from harness_core.same_day import reader; reader()")


def _evening(now: float) -> float:
    """The last 21:00, by the owner's clock."""
    last = datetime.fromtimestamp(now, words.zone()).replace(hour=21, minute=0, second=0, microsecond=0)  # fmt: skip
    return (last - timedelta(days=last.timestamp() > now)).timestamp()


def _clock(at: float, form: str = "%d %b %H:%M") -> str:
    return datetime.fromtimestamp(at, words.zone()).strftime(form)


def _others(world: desk.World) -> Row:
    """What was read on the other machines. If two know one point, the later "gone" counts."""
    found: Row = {}
    for one in world.older.values():
        for id_, p in one.get("same", {}).items():
            if id_ not in found or p["gone"] > found[id_]["gone"]:
                found[id_] = p
    return found


def _points(state: Path, world: desk.World) -> Row:
    """What the reports of all machines say."""
    others = _others(world)
    return others | {id_: p | {"gone": max(p["gone"], others.get(id_, p)["gone"])} for id_, p in everywhere(state).items()}  # fmt: skip


def _piece(what: str, known: Collection[str], project: str, rows: int) -> tuple[str, str]:  # fmt: skip
    """The piece that a point names, and its words. Without a colon after it a number is none: "404 for an empty bill". Whoever
    counts their points begins with 1, and "UTF-8" is no ticket of this project either."""
    if hit := _PIECE.match(what):
        key, number, name, after = hit.groups()
        if number and (number in known or int(number) > rows) and (not key or colophon_tickets.project_named([project], [{"key": key}])):  # fmt: skip
            return number, after
        if name and len(its := read_words.numbers(name) or {name}) == 1 and its <= {*known}:  # fmt: skip
            return its.pop(), after
    return "", what


def _same(a: str, b: str) -> bool:
    """The same words, and the same file if both name one: only its line may have moved. Two lines for one fault cost a line, and
    one line for two loses one."""
    titles = {older_take._title(re.split(r" · | Where: ", text)[0]) for text in (a, b)}  # fmt: skip  # pyright: ignore[reportPrivateUsage]
    files = {hit[1] for text in (a, b) if (hit := older_read._PLACE.search(text))}  # fmt: skip  # pyright: ignore[reportPrivateUsage]
    return len(titles) == 1 and len(files) < 2


def _take(points: Row, others: Row, about: Row, text: str, own: bool) -> tuple[list[int], list[str]]:  # fmt: skip
    """Take in one report. Say which of its lines nobody can file, and what is open where the words of a "gone" are others."""
    ids, said, lines = defaultdict[str, list[str]](list), read_words.said(text, own), text.split("\n")  # fmt: skip
    # The word about a piece often stands right below its last point, and is no part of that.
    ready = {one.line for one in said} | {*read_words.odd(text)}
    below = pieces.below("\n".join("" if n in ready and not _STAYS.match(line) else line for n, line in enumerate(lines, 1)), readings.SAME_DAY)  # fmt: skip
    good, rest, wrong = pieces.findings(below)
    for one in said:
        for name in read_words.numbers(one.unit) or {one.unit}:
            ids[name] += [sha.rpartition("..")[2] for sha in one.ids]
    there = {id_: p for id_, p in (others | points).items() if p["project"] == about["project"]}  # fmt: skip
    known = {*ids, *(p["piece"] for p in there.values())}
    # What a point is about that names no piece, if the report is about one.
    read = [sha for _, sha in _VERDICT.findall(text)] or (len(ids) == 1 and [*ids.values()][0]) or []  # fmt: skip
    bad, mine, lost = [first for _, first, _ in wrong], list[Row](), set[str]()
    for row in (rows := [*good, *rest]):
        if not (hit := _POINT.match(row)) or not older_read.safe(row):
            bad += [] if older_read._NONE.match(row) else [row]  # pyright: ignore[reportPrivateUsage]
            continue
        piece, what = _piece(hit[2], known, about["project"], len(rows))
        piece = piece or about["unit"] or _NAMELESS
        # One point is known by its number and its words, and not by its reader or by a machine.
        near = sorted(((id_, p) for id_, p in there.items() if p["piece"] == piece or _NAMELESS in (p["piece"], piece) or about["unit"] and p.get("unit") == about["unit"]), key=lambda one: bool(one[1]["gone"]))  # fmt: skip
        tips = ids.get(piece) or read
        id_, same = next(((id_, p) for id_, p in near if _same(p["what"], what)), ("", None))  # fmt: skip
        if hit[1] == "GONE":
            # Whoever says so, only not whoever has made it.
            if same and about["reader"][1] not in same["who"]:
                p = there[id_] = points.setdefault(id_, same | {"told": True, "unit": ""})  # fmt: skip
                p["gone"] = p["gone"] or about["at"]
            else:
                lost.add(piece)
        elif same and (not same["gone"] or {*tips} <= {*same["was"]}):  # fmt: skip
            mine.append(same)
        else:
            # New, or it has come back in a later commit. A copy of the first report has none that is new.
            id_ = neighbours_list.digest([about["project"], piece, what, *(tips if same else ())])  # fmt: skip
            points[id_] = there[id_] = about | {"piece": piece, "weight": hit[1], "what": threads.one_line(what, 600), "gone": 0, "live": 0, "ids": [], "was": [], "who": []}  # fmt: skip
            mine.append(points[id_])
    for p in points.values():
        if p["reader"] == about["reader"]:
            its = any(p is one for one in mine) or about["unit"] and p["unit"] == about["unit"]  # fmt: skip
            p["ids"] = ids.get(p["piece"]) or its and read or p["ids"]
            p["was"] = sorted({*p["was"], *p["ids"]})
    odd = [n for n, line in enumerate(lines, 1) if any(row[:40] in " ".join(line.split()) for row in bad)]  # fmt: skip
    # Of what had stopped a piece nothing is open here, and then nothing is wrong either.
    return odd, [f"{p['piece']}: {threads.one_line(p['what'], 70)}" for p in there.values() if p["piece"] in lost and not p["gone"]]  # fmt: skip


def _about(state: Path, held: Row, now: float) -> None:
    """Who made the commits of the open pieces on this machine, and every hour whether they are live."""
    open_ = [p for p in held["points"].values() if not p["gone"]]
    ids = {sha for p in open_ for sha in p["ids"]}
    held["made"] = made = {sha: who for sha, who in held.get("made", {}).items() if sha in ids}  # fmt: skip
    hourly, held["hour"], live = held.get("hour") != now // 3600, now // 3600, set[str]()  # fmt: skip
    # Another machine may bring a commit a little later, and for one of some days ago a busy store can need more than the limit.
    held["first"] = first = {sha: held.get("first", {}).get(sha, now) for sha in ids}
    young = {sha for sha in ids if now - first[sha] <= 600}
    asks = (ids if hourly else young) - made.keys()
    for repo in older.repositories(state).values() if hourly or asks else ():
        # One that is broken takes nothing from the others.
        with suppress(HarnessError, OSError):
            # harness: allow-loop-io a few questions for each repository, and only while something is open
            if there := own_changes.here(repo, ids):
                made |= who_made.threads_of(repo, [sha for sha in there if sha in asks], 2)  # fmt: skip
                if hourly and (tip := older_git.version(repo).tip):
                    out = own_changes.copies(repo, [tip], now)
                    live |= {sha for sha, one in own_changes.left(repo, there).items() if one.key in out}  # fmt: skip
    for p in open_:
        p["live"] = p["live"] or (now if p["ids"] and live.issuperset(p["ids"]) else 0)
        if (young - made.keys()).isdisjoint(p["ids"]):
            p["who"] = sorted({made.get(sha, "") for sha in p["ids"]}) or [""]


def _lead(world: desk.World, p: Row) -> Address | None:
    """Whoever leads the writer, or else has asked for the reading, or else leads the reader. A page that a lead has passed on is
    the lead's. If none of them is known, whoever leads in that project, and never the writer or the reader."""
    who, reader = [(p["home"], one) for one in p["who"] if one], (p["reader"][0], p["reader"][1])  # fmt: skip
    passed = [reader] if reader not in who and reader in map(world.now, world.led.values()) else []  # fmt: skip
    by = [world.now((p["by"][0], p["by"][1]))] if p["by"] else []
    leads = [*(who_hears.leads(world, one) for one in who), *passed, *by, who_hears.leads(world, reader)]  # fmt: skip
    not_ = {*who, reader} - {*passed}
    if one := next((one for one in leads if one and one not in not_), None):
        return one
    there = next((one for one, name in world.projects.items() if name == p["project"]), None)  # fmt: skip
    return who_hears._leads_there(world, there, not_) if there else None  # pyright: ignore[reportPrivateUsage]


def _names(world: desk.World, p: Row) -> str:
    """A child of T3 is settled once it is done, and then its title isn't known any more."""
    known = [desk.unit_of(world.titles.get((p["home"], who), ("a thread that is closed", 0))[0]) if who else "somebody not known here" for who in p["who"] or [""]]  # fmt: skip
    return f"by {' or '.join(dict.fromkeys(known))}"


def _tell(state: Path, world: desk.World, now: float, held: Row) -> None:
    """One line for each report, on the desk of the writer while they are at work. Else, or if nobody is sure who it was, it lies
    with their lead, and whoever has read it keeps it. The desk brings it to every machine, and says it once. What has another form
    goes to the reader in the same way, and most of them have ended by then."""
    lines = defaultdict[tuple[Address, str], list[Row]](list)
    before = {(line.lead, line.unit): line for line in world.lines if line.sender[1].startswith(_TODAY)}  # fmt: skip

    def whom(person: Address | None, p: Row, unit: str) -> Address | None:
        both = person, _lead(world, p)
        works = person and who_hears.reach(world, person).how == who_hears.STEP
        read = (one for one in both if one and (line := before.get((one, unit))) and line.at >= p["at"] and who_hears.has_read(world, line, one))  # fmt: skip
        return next(read, both[not works] or person)

    for p in held["points"].values():
        if p["gone"] or p["told"] or not p["who"] or now - p["at"] > _DAY:
            continue
        sure, unit = len(p["who"]) == 1 and p["who"][0], f"due today, {p['source']}"
        if to := whom((p["home"], sure) if sure else None, p, unit):
            lines[to, unit].append(p)
    said = defaultdict[Address, dict[str, tuple[str, float]]](dict)
    for (to, unit), its in lines.items():
        text = "; ".join(f"{p['piece']} {p['weight']}, {_names(world, p)}: {threads.one_line(p['what'], 110)}" for p in its)  # fmt: skip
        said[to][unit] = f"{len(its)} to repair. {text}", max(p["at"] for p in its)
    for one in held["odd"].values():
        text = [f"Lines {', '.join(map(str, one[name]))}: {form}" for name, form in _FORMS.items() if one[name]]  # fmt: skip
        text += [f"What is gone has the words of what is open: {'; '.join(one['open'])}."] if one["open"] else []  # fmt: skip
        unit = f"the form of {one['source']}"
        if text and now - one["at"] < _DAY and (to := whom((one["reader"][0], one["reader"][1]), one, unit)):  # fmt: skip
            said[to][unit] = " ".join((*text, "Write them anew there.")), one["at"]  # fmt: skip
    _write(state, world, now, _TODAY, said)


def _write(state: Path, world: desk.World, now: float, by: str, said: Mapping[Address, dict[str, tuple[str, float]]]) -> None:  # fmt: skip
    before = defaultdict[str, Row](dict)
    for line in world.lines:
        if line.sender[0] == world.here and line.sender[1].startswith(by):
            before[line.sender[1]][line.unit] = line.text, line.at
    new = {by + desk.key(*to): (to, {unit: (threads.one_line(text, desk.LETTERS), at) for unit, (text, at) in its.items()}) for to, its in said.items()}  # fmt: skip
    if before != {name: its for name, (_, its) in new.items()}:
        with desk.writing(state) as db:
            # harness: allow-loop-io one call for each lead or writer with something, and only when it has changed
            for name in before.keys() | new.keys():
                desk.reports(db, name, *new.get(name, (None, dict[str, Any]())))
        desk.spread(state, now)


# ---- The machine that writes the tickets --------------------------------------------------------------------------------


def reader() -> None:
    """A process of its own, because Colophon takes a while."""
    neighbours_meet.quietly(older_board.WHOLE_S)
    config, now = paths.resolve(), time.time()
    os.environ["PATH"] = f"{config.home / '.local/bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}"  # fmt: skip
    for name in ("COLOPHON_CONVERSATION", "COLOPHON_AGENT"):
        os.environ.pop(name, None)
    world = desk.world(config.state, threads.machine())
    points = _points(config.state, world)
    lines = {id_: one for id_, one in _kept(config.state, "lines").items() if id_ in points}  # fmt: skip
    try:
        away = _file(config, points, lines)
    except HarnessError:
        away = True
    # Where Colophon is away the next look begins again, and until then the leads are told what is in no ticket.
    _keep(config.state, now, lines=lines, **({"begun": {"at": now}} if away else {}))
    open_ = [p | {"ticket": key, "id": id_[:6] if hidden else ""} for id_, p in points.items() for key, done, _, hidden in [lines.get(id_, ("", False, "", False))] if not p["gone"] and not done]  # fmt: skip
    _remind(config.state, world, open_, now)


def _file(config: paths.HarnessPaths, points: Row, lines: Row) -> bool:
    """Each point as a line of the open ticket that has its piece, and a tick once a reader says that it is gone. One that
    somebody else has ticked is through as well. Where a call fails the point has no ticket yet, and its lead is told that. True if
    one did."""
    rules, by = WorkspaceScan(config).ruleset(config.home), defaultdict[str, Row](dict)
    projects, away = colophon_tickets.list_projects() if points else [], False
    for id_, p in points.items():
        by[colophon_tickets.project_named([p["project"]], projects)][id_] = p
    for project in by.keys() - {""}:
        try:
            # harness: allow-loop-io two questions for each project with a point, and one call for each ticket with something new
            there = {one.key: one for one in pieces.opened(project)}
        except HarnessError:
            away = True
            continue
        new = defaultdict[str, dict[str, Row]](dict)
        for id_, p in by[project].items():
            if id_ in lines:
                key, done, line, hidden = lines[id_]
                # Its words may be others by now. One that isn't open any more has been ticked or taken out, or its ticket is closed.
                if not done and (key not in there or line not in there[key].ids):
                    lines[id_] = [key, True, line, hidden]
                elif not done and p["gone"]:
                    new[key][id_] = {"id": line, "kind": "todo", "state": "done"}
                continue
            number = f"{project}-{p['piece']}"
            key = next((one.key for one in there.values() if one.key == number or any(line.endswith(f" · {number}") for line in one.lines)), "")  # fmt: skip
            if key and not p["gone"]:
                head = f"{p['weight']} from a reading of {number}"
                text = f"{head}: {p['what']} ({p['source']})"
                if hidden := bool(leak.scan_text(rules, text, path="text").hits):
                    # The name of the report can be what may not stand there. The line of the evening has these letters.
                    text = f"{head}, with words that may not stand here: {id_[:6]}"
                new[key][id_] = pieces.line(key, text) | {"hidden": hidden}
        for key, rows in new.items():
            try:
                hidden = {id_: row.pop("hidden", False) for id_, row in rows.items()}
                pieces.put(key, [*rows.values()], anew=True)
                lines |= {id_: [key, "state" in row, row["id"], hidden[id_]] for id_, row in rows.items()}  # fmt: skip
            except HarnessError:
                away = True
    return away


def _remind(state: Path, world: desk.World, open_: list[Row], now: float) -> None:
    """At 21:00 one line for each lead: what is still open, the oldest first. What has no open ticket is said at once."""
    last, day = _evening(now), "%d %b"
    said = defaultdict[Address, dict[str, tuple[str, float]]](dict)
    leads = defaultdict[Address, list[Row]](list)
    for p in sorted(open_, key=lambda p: p["at"]):
        if lead := _lead(world, p):
            leads[lead].append(p)

    for lead, its in leads.items():
        # What has no ticket can't be ticked, so it is through once the lead has taken the line off the desk.
        taken = world.mark(desk.key(_EVENING + desk.key(*lead), _NONE)).over
        its = [p for p in its if p["ticket"] or p["at"] > taken]
        if old := [p for p in its if p["at"] < last]:
            text = "; ".join(f"{p['piece']} {p['weight']} since {_clock(p['at'], day)}{f', live since {_clock(p["live"], day)}' if p['live'] else ''}, {_names(world, p)}{f' ({p["id"]}: {threads.one_line(p["what"], 90)})' if p['id'] else ''}" for p in old)  # fmt: skip
            said[lead]["due the same day, still open"] = f"{len(old)}, the oldest first: {text}", last  # fmt: skip
        if none := [p for p in its if not p["ticket"]]:
            text = "; ".join(f"{p['piece']} {p['weight']}: {threads.one_line(p['what'], 90)}" for p in none)  # fmt: skip
            said[lead][_NONE] = f"Take this line once they are repaired or filed. {text}", none[-1]["at"]  # fmt: skip
    _write(state, world, now, _EVENING, said)
