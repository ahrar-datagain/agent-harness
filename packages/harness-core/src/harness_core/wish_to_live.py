"""From the wish to live, for one ticket or for many: when somebody asked for it, which parts went live when, and for how long each of
them only waited for a reader and for the release.

Nothing is estimated, and what no record says is None. A part is a version that was seen running, with a commit whose title names the
ticket. The records are read once for all tickets, and Git is asked the same few questions for each repository that goes live from this
machine. Colophon is asked twice for each two hundred tickets, and once more for each that has the owner's words in it: its lists come
without the text."""

import re
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime
from functools import partial
from heapq import nlargest
from itertools import batched
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    colophon_tickets,
    desk,
    live,
    older,
    older_git,
    parity,
    paths,
    readings,
    threads,
    who_has,
    who_read,
    words,
    work_graph,
)
from harness_core.colophon_tickets import ISSUE_KEY_RE
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.readings import Reading
from harness_core.who_read import Word

WORDS, OPENED = "the owner's words", "opened"
YES, NO, NOBODY, UNKNOWN = "yes", "no", "nobody", "unknown"
NONE, MUTE = "Colophon has no such ticket", "Colophon doesn't say it right now"
_WISH: Final = re.compile(r"owner['’]s words, (\d{1,2} [A-Z][a-z]{2}),? (\d\d:\d\d): *[\"“]([^\"”]+)")  # fmt: skip
_KEYS: Final = 200
"""So many tickets Colophon is asked about in one question."""
_NEAR: Final = 5
"""So many hand-ins are compared with a commit that was put together anew: those that share most of its files, the last ones first."""
_BACK_S: Final = 14 * 86_400
"""So long before a version its readers are looked for."""

type _Commits = Mapping[str, Any]
type _Version = tuple[str, float]


def _named(commit: Any) -> set[str]:
    """The tickets of a commit. Its text also names others that it only rests on, and what a merge brings says it itself."""
    if len(commit.parents) > 1:
        return set()
    lines = (line.strip() for line in commit.text.splitlines())
    return {*ISSUE_KEY_RE.findall(commit.title)} or {one for one in lines if ISSUE_KEY_RE.fullmatch(one)}  # fmt: skip


def _brought(versions: Sequence[_Version], commits: _Commits) -> dict[str, _Version]:
    """With which version each commit went live first."""
    found: dict[str, _Version] = {}
    for version in versions:
        todo = [version[0]]
        while todo:
            if (one := todo.pop()) in commits and one not in found:
                found[one] = version
                todo += commits[one].parents
    return found


def _under(tip: str, off: Mapping[str, Sequence[str]], commits: _Commits) -> tuple[set[str], set[str]]:  # fmt: skip
    """What a commit stands on, itself included: what never came onto the line under this number, and what went live."""
    todo, own, on = [tip], set[str](), set[str]()
    while todo:
        one = todo.pop()
        if one in off and one not in own:
            own.add(one)
            todo += off[one]
        elif one in commits and one not in on:
            on.add(one)
            todo += commits[one].parents
    return own, on


class _Verdict(NamedTuple):
    """What a reader had said of a commit by the time it went live, and when it was handed in for that. `same` if they had it just as it is."""

    yes: bool
    at: float
    handed: float
    reading: Reading | None = None
    same: bool = True


def _said(state: Path, repo: Path, base: str, brought: Mapping[str, _Version], wanted: Collection[str], heard: Sequence[Word], ours: Mapping[str, Reading], answered: Collection[tuple[str, str]], now: float) -> tuple[dict[str, _Verdict], set[str]]:  # fmt: skip
    """By the record that the release asks too, as it was when each commit went live: by its number, or the same change under another one.
    A no holds until its own reader takes it back, and has answered every hand-in before it. A repair can lie in a commit that names no ticket
    or another one, so it is asked for all. And those of which that record can't say it clearly."""
    found: dict[str, _Verdict] = {}
    unsure = set[str]()
    until = {one: at for one, (_, at) in brought.items()}
    answers = who_read.answers(state, repo, [*brought], [base], heard, now, answered=answered, until=until)  # fmt: skip
    for commit in wanted:
        answer = answers[commit]
        if word := answer.since:
            read = {one.place: ours[id_] for one in (word, *answer.words) if (id_ := one.place.removeprefix("reading ")) in ours}  # fmt: skip
            mine = read.get(word.place)
            refused = max((one.at for one in answer.words if not one.yes), default=0.0)
            hands = [mine.handed] if mine else [one.handed for one in read.values() if refused < one.handed <= word.at]  # fmt: skip
            found[commit] = _Verdict(True, word.at, max(hands, default=0.0), mine)
        elif nos := [one for one in answer.words if not one.yes]:
            found[commit] = _Verdict(False, nos[0].at, 0.0)
        elif answer.state == who_read.LOOK:
            unsure.add(commit)
    return found, unsure


def _alike(repo: Path, newest: str, commits: _Commits, brought: Mapping[str, _Version], wanted: Collection[str], ours: Collection[Reading]) -> tuple[dict[str, _Verdict], set[str]]:  # fmt: skip
    """The same for commits that somebody has put together anew out of what was read: as the graph finds them, by half of their lines. Of the
    piece that is the nearest its last round counts. And those that are too short to prove anything, or that only take lines out: whoever has
    read a piece that touches all of their files can have read them."""
    ends = [brought[one][1] for one in wanted]
    its = [one for one in ours if ends and min(ends) - _BACK_S < one.ended <= max(ends)]  # fmt: skip
    names = sorted({one.tip for one in its})
    full = dict(zip(names, who_has.commits_of(repo, names), strict=True))
    line = [one for one in (older_git.version(repo).tip, newest) if one]
    off = parity.outside(repo, {one for one in full.values() if one}, line)
    under = {name: _under(one, off, commits) for name, one in full.items()}
    files = older_git.files_of(repo, {one for own, _ in under.values() for one in own})
    theirs = {name: {file for one in own for file in files.get(one, ())} for name, (own, _) in under.items()}  # fmt: skip
    near: dict[str, list[tuple[float, float, Reading]]] = {}
    for commit in wanted:
        mine, at = {*commits[commit].files}, brought[commit][1]
        some = [(len(mine & theirs[one.tip]) / len(mine | theirs[one.tip]), one.ended, one) for one in its if at - _BACK_S < one.ended <= at and mine & theirs[one.tip] and commit not in under[one.tip][1]]  # fmt: skip
        near[commit] = nlargest(_NEAR, some, key=lambda one: one[:2])
    has = older_git.stands_there(repo, {(commit, full[one.tip]) for commit, some in near.items() for *_, one in some})  # fmt: skip
    found: dict[str, _Verdict] = {}
    unsure = set[str]()
    for commit, some in near.items():
        close = [one for *_, one in some if work_graph._stands(has, [commit], full[one.tip])]  # pyright: ignore[reportPrivateUsage]  # fmt: skip
        if close:
            one = max((x for x in close if (x.writer, x.unit) == (close[0].writer, close[0].unit)), key=lambda x: x.ended)  # fmt: skip
            stand, many = has[commit, full[one.tip]]
            found[commit] = _Verdict(one.state == readings.GO, one.ended, one.handed, one, stand == many)  # fmt: skip
        elif any(2 * stand >= many if many else theirs[x.tip].issuperset(commits[commit].files) for *_, x in some for stand, many in [has.get((commit, full[x.tip]), (0, 0))]):  # fmt: skip
            unsure.add(commit)
    return found, unsure


def _hours(seconds: float | None) -> float | None:
    return None if seconds is None else round(seconds / 3600, 1)


def _waited(at: float, said: Sequence[_Verdict], changed: float, sure: bool) -> Row:
    """How long a part only waited. It is `ready` with the yes that came last of its commits, or with what was `changed` after it: work that
    went on is no waiting."""
    row: Row = {"reader": NOBODY if sure else UNKNOWN, "read": sum(one.yes for one in said), "handed": None, "began": None, "yes": None, "ready": None, "reader_h": None, "release_h": None}  # fmt: skip
    if not said:
        return row
    if not all(one.yes for one in said):
        return row | {"reader": NO}
    last = max(said, key=lambda one: one.at)
    handed = last.handed if 0 < last.handed <= last.at else None
    began = last.reading.began or None if last.reading else None
    ready = min(at, max(last.at, changed))
    return row | {
        "reader": YES,
        "handed": handed,
        "began": began,
        "yes": last.at,
        "ready": ready,
        "reader_h": _hours(max(0.0, began - handed) if began and handed else None),
        "release_h": _hours(at - ready),
    }


def _nearest(day: str, clock: str, opened: datetime) -> float:
    """No year stands there, so it is the one that lies nearest to the ticket. The time is the owner's own."""
    zone = words.zone() or datetime.now().astimezone().tzinfo
    years = [datetime.strptime(f"{day} {opened.year + n} {clock}", "%d %b %Y %H:%M").replace(tzinfo=zone) for n in (-1, 0, 1)]  # fmt: skip
    return min(years, key=lambda one: abs(one - opened)).timestamp()


def _wished(ticket: Row) -> Row:
    """The first time that stands beside the owner's words, or else when the ticket was opened."""
    opened = datetime.fromisoformat(ticket["created_at"])
    found: list[tuple[float, str]] = []
    for day, clock, said in _WISH.findall(ticket.get("description") or ""):
        with suppress(ValueError):
            found.append((_nearest(day, clock, opened), " ".join(said.split())))
    at, said = min(found, default=(opened.timestamp(), ""))
    return {"at": at, "from": WORDS if found else OPENED, "words": said}


def _tickets(keys: Collection[str]) -> tuple[dict[str, Row], set[str]]:
    """What Colophon has of them, and those whose text it doesn't say right now."""
    rows: dict[str, Row] = {}
    mute = set[str]()

    def asks[T](how: Callable[[str], T], what: str) -> T | None:
        with suppress(HarnessError, LookupError, TypeError, OSError):
            return how(what)
        return None

    def listed(what: str) -> dict[str, Row]:
        its: list[Row] = colophon_tickets.call(["issue", "list", what, "--all", "--json"]) or []  # fmt: skip
        return {row["key"]: row for row in its}

    for some in batched(sorted(keys), _KEYS):
        those = f"key IN ({', '.join(some)})"
        # harness: allow-loop-io one round for each two hundred tickets
        with ThreadPoolExecutor(8) as pool:
            has, worded = pool.map(partial(asks, listed), (those, f"{those} AND description ~ \"owner's words\""))  # fmt: skip
            whole = dict(zip(worded or (), pool.map(partial(asks, colophon_tickets.view_issue), worded or ())))  # fmt: skip
        rows |= (has or {}) | {key: row for key, row in whole.items() if row}
        mute |= {*some} if has is None or worded is None else {key for key, row in whole.items() if not row}  # fmt: skip
    return rows, mute


def _began(world: desk.World, one: Reading) -> float:
    """When its reader began, by the clock here."""
    machine = one.reader[0]
    shift = world.readings[machine][0] if machine != world.here and machine in world.readings else 0  # fmt: skip
    return one.began + shift if one.began else 0.0


def _heard(world: desk.World, its: Collection[str]) -> float:
    """Up to when each of these machines has told what its readers said."""
    if world.unread or world.trouble:
        return 0.0
    return min((at for name, at in world.listed.items() if name in its), default=world.at)  # fmt: skip


type _Found = tuple[
    list[Word], bool, Mapping[str, Reading], Collection[tuple[str, str]]
]
"""What readers have said, whether only machines that are away can miss something, the verdicts of our own readings by their ID, and which
of them repairs which."""


def _parts(state: Path, world: desk.World, repo: str, root: Path, wants: Callable[[str], bool], heard: _Found) -> tuple[float, dict[str, list[Row]]]:  # fmt: skip
    """Since when the versions of one repository are recorded here, and the parts of each ticket that they brought. Another version can have
    taken the place of one that is "not out". That it was seen running stays true."""
    said, whole, ours, answered = heard
    there = sorted((one for one in live.runs(paths.resolve(state_dir=str(state)), root) if one.seen_at and one.state in (live.LIVE, live.NOT_OUT)), key=lambda one: one.seen_at)  # fmt: skip
    if not there:
        return 0.0, {}
    commits = live.between(root, there[0].old, there[-1].new)
    brought = _brought([(one.new, one.seen_at) for one in there], commits)
    by: defaultdict[tuple[_Version, str], list[str]] = defaultdict(list)
    for one in commits:
        for key in filter(wants, _named(commits[one]) if one in brought else ()):
            by[brought[one], key].append(one)
    parts: dict[str, list[Row]] = {}
    if by:
        wanted = {one for its in by.values() for one in its}
        here = {id_: one for id_, one in ours.items() if one.repo == repo}
        verdicts, unsure = _said(state, root, there[0].old, brought, wanted, said, here, answered, world.at)  # fmt: skip
        more, short = _alike(root, there[-1].new, commits, brought, wanted - verdicts.keys() - unsure, here.values())  # fmt: skip
        verdicts, unsure = {**verdicts, **more}, unsure | short
        made = parity.history(root, {there[-1].new}, [there[0].old])[1]
        upto = _heard(world, {one.writer[0] for one in here.values()} | {one.who[0] for one in said})  # fmt: skip
        for ((version, at), key), its in by.items():
            sure = whole and world.at - readings.SOON_S < at <= upto and unsure.isdisjoint(its)  # fmt: skip
            changed = max((made.get(one, 0) for one in its if one not in verdicts or not verdicts[one].same), default=0)  # fmt: skip
            waited = _waited(at, [verdicts[one] for one in its if one in verdicts], changed, sure)  # fmt: skip
            parts.setdefault(key, []).append({"repo": root.name, "version": version, "live": at, "title": commits[its[-1]].title, "commits": len(its), **waited})  # fmt: skip
    return there[0].seen_at, parts


def of(state: Path, world: desk.World, keys: Collection[str] = ()) -> dict[str, Row]:
    """Each of these tickets, or without any all that a version seen here has brought. Times are seconds since 1970, and hours have
    `_h`. `known` says since when the versions of each repository are recorded here, and `gaps` which ones couldn't be read. What a
    machine that is away has told until then holds. If words of readers can be missing for any other reason, nobody can say "nobody"."""
    parts: defaultdict[str, list[Row]] = defaultdict(list)
    known: dict[str, float] = {}
    gaps: list[str] = []
    projects = {key for _, said in world.tickets.values() for key in said.get("keys", ())}  # fmt: skip
    said, missing = who_read.known(state, world.at)
    whole = all(": not heard since " in one for one in missing)
    reads = readings.known(state, world, world.at)
    ours = {one.id: one._replace(began=_began(world, one)) for one in reads.readings if one.state in (readings.GO, readings.FIX)}  # fmt: skip
    heard = said, whole, ours, reads.answered()
    for repo, root in sorted(older.repositories(state).items()):
        if not (state / "live" / repo[:16] / "runs.json").exists():
            continue
        try:
            # harness: allow-loop-io once for each repository that goes live from here, whatever the number of parts
            since, its = _parts(state, world, repo, root, lambda key: key in keys or not keys and key.rpartition("-")[0] in projects, heard)  # fmt: skip
        except (HarnessError, OSError, ValueError) as exc:
            gaps.append(f"{root.name} ({exc.code if isinstance(exc, HarnessError) else type(exc).__name__})")  # fmt: skip
            continue
        if since:
            known[root.name] = since
        for key, some in its.items():
            parts[key] += some
    asked = {*keys} or {*parts}
    rows, mute = _tickets(asked)
    found: dict[str, Row] = {}
    for key in sorted(asked):
        row = rows.get(key)
        wish = _wished(row) if row and key not in mute else {"at": None, "from": "", "words": ""}  # fmt: skip
        its = sorted(parts[key], key=lambda one: one["live"])
        for one in its:
            one["after_h"] = _hours(one["live"] - wish["at"] if wish["at"] else None)
        found[key] = {"ticket": key, "name": row["summary"] if row else "", "wish": wish, "parts": its, "known": known, "gaps": gaps, "unsure": MUTE if key in mute else "" if row else NONE}  # fmt: skip
    return found


def lines(row: Row) -> list[str]:
    """The same for a person, in the owner's own time."""
    clock, wish, parts = words.told_at, row["wish"], row["parts"]

    def waited(one: Row) -> str:
        if one["reader"] == YES:
            reader = "how long for a reader isn't known"
            if one["reader_h"] is not None:
                reader = f"{one['reader_h']} h for a reader"
            elif one["handed"]:
                reader = f"the yes came {_hours(one['yes'] - one['handed'])} h after the hand-in, and when that reader began isn't recorded"  # fmt: skip
            some = f" (a reader's yes for {one['read']} of its {one['commits']} commits)" if one["read"] < one["commits"] else ""  # fmt: skip
            return f"it only waited {one['release_h']} h for the release, {reader}{some}"  # fmt: skip
        return {
            NO: "a reader found something in it, and hadn't taken that back when it went live",
            NOBODY: "nobody read it before it went live",
            UNKNOWN: "whether a reader said yes isn't known",
        }[one["reader"]]

    asked = f"{clock(wish['at'])}  asked for" if wish["at"] else f"When it was asked for isn't known: {row['unsure']}"  # fmt: skip
    said = f": “{threads.one_line(wish['words'], 160)}”" if wish["words"] else ", counted from when the ticket was opened" if wish["at"] else ""  # fmt: skip
    out = [f"From the wish to live, {row['ticket']}:", f"  {asked}{said}"]
    for one in parts:
        after = f" after {one['after_h']} h" if one["after_h"] is not None else ""
        out += [f"  {clock(one['live'])}  live{after}: {threads.one_line(one['title'], 100)} ({one['version'][:9]})", f"      {waited(one)}"]  # fmt: skip
    if row["gaps"]:
        out.append(
            f"  What went live can't be read right now for {', '.join(row['gaps'])}."
        )
    since = ", ".join(f"{name} since {clock(at)}" for name, at in row["known"].items())
    if not since:
        return [*out, *["  Nothing goes live from this machine, so it can't say what did."] * (not row["gaps"])]  # fmt: skip
    none = "" if parts else "No part is recorded as live. "
    return [*out, f"  {none}Found are versions with a commit whose title names the ticket. Recorded here: {since}."]  # fmt: skip
