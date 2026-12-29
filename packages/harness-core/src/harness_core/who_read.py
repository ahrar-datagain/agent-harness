"""Who has said yes or no to a commit. What readers say is written down here by itself, and asked by commit.

Nobody has to know of it: at the look that runs anyway it takes the words out of T3's messages, and out of our own readings. Each
machine keeps its own and gives them to the others with all the rest.

It may only ever be wrong in one direction. A yes that isn't found costs a question, and a false one puts something live that
nobody has read. So a commit has a word only if the word names it or what it was laid from, and whatever isn't clear is for a person."""

import json
import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial
from itertools import product
from operator import attrgetter
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    migration_view,
    neighbours,
    neighbours_list,
    older_read,
    parity,
    read_words,
    readings,
    threads,
    who_has,
)
from harness_core import words as words_
from harness_core.errors import HarnessError
from harness_core.leak.repository import lines
from harness_core.neighbours import Row
from harness_core.neighbours_list import READ, READ_BEFORE
from harness_core.threads import Address

DAY: Final = 86_400
EACH_S: Final = 50
"""A look runs more often than that where much is going on."""
KEPT_S: Final = 30 * DAY
SHOWN_S: Final = 5
"""T3 shows a message some hundredths of a second after the time that it carries. So a look begins a little before the end of the last one."""
LATE_S: Final = 900
"""Machines meet at least every ten minutes. Of one that was heard longer ago nobody knows what was said there since."""
YES: Final = "yes"
NO: Final = "no"
LOOK: Final = "look"
NOBODY: Final = "nobody"
_PATCH: Final = "patch-id"
_OURS: Final = "reading "
_PICKED: Final = re.compile(r"cherry picked from commits? (?:[0-9a-f]{40}\.\.)?([0-9a-f]{40})")  # fmt: skip
_DDL: Final = """
CREATE TABLE IF NOT EXISTS read_words(
  place TEXT NOT NULL, line INTEGER NOT NULL, nth INTEGER NOT NULL, unit TEXT NOT NULL, yes INTEGER NOT NULL, ids TEXT NOT NULL,
  at REAL NOT NULL, who TEXT NOT NULL, model TEXT NOT NULL, PRIMARY KEY(place, line, nth)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS read_ids(
  about TEXT NOT NULL, id TEXT NOT NULL, said TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(about, id)
) STRICT, WITHOUT ROWID;
"""


class Word(NamedTuple):
    """What somebody has said of commits, and where: in a message or in one of our readings. `nth` is which one in its line."""

    place: str
    line: int
    nth: int
    unit: str
    yes: bool
    ids: tuple[str, ...]
    at: float
    who: Address
    model: str
    machine: str = ""

    def row(self) -> list[Any]:
        return [*self[:4], int(self.yes), json.dumps(self.ids), self.at, neighbours_list.join(self.who), self.model]  # fmt: skip


_WORDS: Final = (
    "SELECT place, line, nth, unit, yes, ids, at, who, model FROM read_words"
)


def _word(row: Sequence[Any], shift: float = 0, machine: str = "") -> Word:
    place, line, nth, unit, yes, ids, at, who, model = row
    return Word(place, line, nth, unit, bool(yes), tuple(json.loads(ids)), at + shift, neighbours.address(who), model, machine)  # fmt: skip


def store(state: Path) -> Path:
    return state / "readings" / "words.sqlite3"


def look(state: Path, here: str, now: float, *, at_once: bool = False) -> None:
    """Take in what was said since the last look. A yes counts only in an answer of one's own. In a message to somebody it can be an
    order that shows what to say, or a line of somebody else. A no counts there too. Pages aren't read: nobody can tell whose one is.

    Whatever it couldn't take in until `now`, however little, is said to all, and holds until a look has it: a no can be in there."""
    at = store(state)
    with migration_view.opened(at) as db:
        kept: Row = migration_view.kept(db, "cursor") if db else {}
    before: Row = kept.get("cursor", {"at": now - older_read.WATCHED_S})
    if 0 <= now - before["at"] < EACH_S and not at_once:
        return
    before = {**before, "at": min(before["at"], now) - ("span" not in before) * SHOWN_S}  # fmt: skip
    texts, cursor = older_read.messages(here, before, now, ("READY",))
    new = _readings(state, before["at"] if kept else 0)
    for one in (one for one in texts if not one.first):
        own, model = one.reader[1] == one.thread, f"{one.provider} {one.model}".strip()
        new += [Word(one.id, *w, one.at, one.reader, model) for w in read_words.said(one.text) if own or not w.yes]  # fmt: skip
    with migration_view.writing(state, at, also=_DDL) as db:
        had = db.execute("SELECT count(*) FROM read_words").fetchone()
        db.executemany("INSERT OR IGNORE INTO read_words(place, line, nth, unit, yes, ids, at, who, model) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)", [w.row() for w in new])  # fmt: skip
        news = had != db.execute("SELECT count(*) FROM read_words").fetchone()
        db.execute("DELETE FROM read_words WHERE at < ?", (now - KEPT_S,))
        db.execute("DELETE FROM read_ids WHERE at < ?", (now - KEPT_S,))
        of = migration_view.kept(db, "of").get("of", 0) + bool(news)
        behind = (
            f"it is still reading what was said since {clock(cursor['at'])}"
            if cursor["at"] < now
            else ""
        )
        neighbours_list.keep(db, now, cursor=cursor, of=of, why=behind)


def _readings(state: Path, since: float) -> list[Word]:
    """GO and FIX of our own readings. Whoever asked for one has it on their machine."""
    with migration_view.opened(readings.store(state)) as db:
        ask = "SELECT id, ended, unit, state, base, tip, reader, model FROM readings WHERE ended > ? AND state IN ('go', 'fix')"
        rows = db.execute(ask, (since - 60,)).fetchall() if db else []
        orders = readings.orders(db, [x[0] for x in rows]) if db else {}
    return [verdict(id_, at, unit, said, base, tip, neighbours.address(reader), model, orders.get(id_, (0, "", ()))[2]) for id_, at, unit, said, base, tip, reader, model in rows]  # fmt: skip


def verdict(id_: str, at: float, unit: str, state: str, base: str, tip: str, reader: Address, model: str, also: Sequence[str] = ()) -> Word:  # fmt: skip
    """The verdict of one of our readings as a word like any other."""
    ids = (f"{base}..{tip}" if base else tip, *(also if state == readings.GO else ()))
    return Word(f"{_OURS}{id_}", 1, 0, unit[: read_words.UNIT], state == readings.GO, ids, at, reader, model.replace("/", " ", 1))  # fmt: skip


def everywhere(state: Path, of: str, now: float) -> dict[str, Row]:
    """What this machine tells the others, in two parts: what was said today, and all before. Nothing if they have it already.
    One that nobody could take in must not hold up all that this machine says, so it is only counted."""
    with migration_view.opened(store(state)) as db:
        if db is None:
            return {}
        kept, midnight = migration_view.kept(db, "of", "why"), now // DAY * DAY
        why = str(kept.get("why", ""))
        if of == (of := f"{midnight:.0f} {kept.get('of', 0)} {why}".strip()):
            return {}
        rows = [_word(row) for row in db.execute(_WORDS)]
    said: dict[bool, list[Any]] = {True: [], False: []}
    for w in rows:
        w = w if older_read.safe(w.unit) else w._replace(unit="")
        with suppress(ValueError, TypeError):
            said[w.at >= midnight].append(neighbours_list.said_of(w.row()))
    if lost := len(rows) - len(said[True]) - len(said[False]):
        why = why or f"{lost} words can't be passed on"
    return {READ: {"of": of, "why": why, "words": said[True]}, READ_BEFORE: {"words": said[False]}}  # fmt: skip


def fails(state: Path, exc: Exception, now: float) -> None:
    """A look that failed is said to the others, or they would take silence for "nobody has said anything"."""
    code = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    with migration_view.writing(state, store(state), also=_DDL) as db:
        neighbours_list.keep(db, now, why=f"its messages can't be read ({code})")


def hears(state: Path, now: float) -> None:
    """Take in all that was said here until now, for whoever is about to do something that a no has to stop. The look of the minute can be a
    minute old. What can't be read is said to all, and holds up nobody here."""
    for ask in (partial(look, state, threads.machine(), now, at_once=True), partial(readings.look_all, state, now)):  # fmt: skip
        try:
            # harness: allow-loop-io the words first, because taking them in says that all could be read
            ask()
        except (*neighbours.broken(), TypeError, LookupError) as exc:
            fails(state, exc, now)


def known(state: Path, now: float) -> tuple[list[Word], list[str]]:
    """All words that count, the oldest first, and a sentence for each machine whose words can be missing."""
    words, silent = heard(state, now)
    return words, [f"{one.name}: {one.why}" for one in silent]


def with_verdicts(words: Sequence[Word], reads: readings.Known) -> list[Word]:
    """These words and the verdicts of our own readers that aren't among them yet. A machine tells its verdicts at once, and all that was said
    there only every other minute."""
    there = {x.place for x in words}
    its = (verdict(x.id, x.ended or x.when, x.unit, x.state, x.base, x.tip, x.reader, x.model, x.also) for x in reads.readings if x.state in (readings.GO, readings.FIX))  # fmt: skip
    separate = reads.separate() | {w.ids[0].rpartition("..")[2] for w in words if _ours(w) and w.ids}  # fmt: skip
    all_ = sorted([*words, *(x for x in its if x.place not in there)], key=lambda x: x.at)  # fmt: skip
    return [w._replace(ids=(w.ids[0], *(x for x in w.ids[1:] if x not in separate))) if _ours(w) and len(w.ids) > 1 else w for w in all_]  # fmt: skip


class Silent(NamedTuple):
    """A machine whose words can be missing here, and why. `itself`: it says so, and it will say when that is over."""

    machine: str
    name: str
    why: str
    itself: bool = False


def heard(state: Path, now: float) -> tuple[list[Word], list[Silent]]:
    """The same, with the address of each machine that can't be asked. One that was never met has none."""
    here, missing, words = threads.machine(), list[Silent](), list[Word]()
    with migration_view.opened(store(state)) as db:
        kept: Row = migration_view.kept(db, "cursor", "why") if db else {}
        words += [_word(row) for row in db.execute(_WORDS)] if db else []  # fmt: skip
    last = kept.get("cursor", {}).get("at", 0.0)
    if why := kept.get("why") or ("" if now - last < LATE_S else f"it has not looked since {clock(last)}" if last else "it has never looked"):  # fmt: skip
        missing.append(Silent(here, "this machine", why, itself=True))
    names: dict[str, tuple[str, float]] = {}
    said: dict[str, dict[str, str]] = defaultdict(dict)
    refused: Row = {}
    with neighbours.opened(state) as db:
        if db is None:
            missing.append(Silent("", "the other machines", "this one has met none"))
        else:
            names = {id_: (name, at) for id_, name, at in db.execute("SELECT id, name, heard FROM machines")}  # fmt: skip
            refused = migration_view.kept(db, "refused").get("refused", {})
            ask = "SELECT name, problem FROM lines WHERE id = '' AND problem <> ''"
            missing += [Silent("", name, why) for name, why in db.execute(ask) if "no threads" not in why]  # fmt: skip
        for part in neighbours_list.parts(db, READ, READ_BEFORE) if db else ():
            said[part.machine][part.name] = part.said.get("why", "")
            if part.machine != here:
                name = names.get(part.machine, (part.machine, 0))[0]
                words += [_word(row, part.shift, name) for row in part.said["words"]]
    for id_, (name, at) in names.items():
        if id_ == here:
            continue
        if now - at > LATE_S:
            missing.append(Silent(id_, name, f"not heard since {clock(at)}"))
        elif refused.get(id_, {}).keys() & {READ, READ_BEFORE}:
            missing.append(Silent(id_, name, "what was said there can't be read here"))
        elif said[id_].keys() != {READ, READ_BEFORE}:
            missing.append(Silent(id_, name, "its harness doesn't tell yet what was said there"))  # fmt: skip
        elif why := said[id_][READ]:
            missing.append(Silent(id_, name, why, itself=True))
    return sorted(words, key=lambda w: w.at), missing


class Answer(NamedTuple):
    """`state` is yes, no, nobody, or look if a person has to. `how` says by which way the first word belongs to the commit, and `since` is
    the word that made it a yes."""

    state: str
    how: str
    words: list[Word]
    title: str = ""
    since: Word | None = None


class _About(NamedTuple):
    title: str
    came: tuple[str, ...]


def asked(repo: Path, names: Sequence[str]) -> tuple[list[str], list[str]]:
    """The commits that are meant, the oldest first, and what lies below all of them. One range can begin where another one
    ends, so of several beginnings the one below all of them counts."""
    ranges = [name.split("..", 1) for name in names if ".." in name]
    ends = who_has.commits_of(repo, [x for both in ranges for x in both])
    single = who_has.commits_of(repo, [name for name in names if ".." not in name])
    if not all([*ends, *single]):
        raise HarnessError("commit_unknown")
    lows, found = ends[::2], dict[str, None]()
    for low, high in zip(lows, ends[1::2], strict=True):
        found |= dict.fromkeys(reversed(parity.history(repo, [high], [low])[0]))
    if single:
        base = parity.read(repo, "merge-base", "--octopus", *single, missing=True).decode().strip()  # fmt: skip
        up = parity.read(repo, "rev-list", "--parents", "-1", base) if base else b""
        lows += up.decode().split()[1:]
    if len({*lows}) > 1:
        lows = parity.read(repo, "merge-base", "--octopus", *lows, missing=True).decode().split()  # fmt: skip
    return [*(found | dict.fromkeys(single))], lows


def _about(repo: Path, ids: Collection[str]) -> dict[str, _About]:
    """The title and the origins of those that are here, in one question."""
    raw = parity.read(repo, "log", "--no-walk=unsorted", "--stdin", "--format=%H%x00%s%x00%B%x01", data=lines([*ids])) if ids else b""  # fmt: skip
    rows = [x.strip("\n").split("\0") for x in raw.decode(errors="replace").split("\1")]
    return {row[0]: _About(row[1], tuple(_PICKED.findall(row[2]))) for row in rows if len(row) == 3}  # fmt: skip


def _here(state: Path, repo: Path, ids: Collection[str], now: float | None) -> set[str]:
    """Those that this repository has. Git looks long for one that it doesn't have, and half of what readers name is in another
    repository. So what that one has isn't asked, unless it shares some commits with this one. What was here once is asked again,
    because Git clears away what no branch has."""
    about, apart = str(parity.store(repo)), defaultdict[str, list[str]](list)
    with migration_view.opened(store(state)) as db:
        for of, x in db.execute("SELECT about, id FROM read_ids WHERE about NOT IN (?, ?) ORDER BY at DESC", (_PATCH, about)) if db else ():  # fmt: skip
            apart[of].append(x)
    some = {of: {*its[:20], *its[-20:]} for of, its in apart.items()}
    asked = {*ids}.difference(*apart.values()).union(*some.values())
    found = {x for x in who_has.commits_of(repo, [*asked]) if x} if asked else set[str]()  # fmt: skip
    if shared := [x for of, its in apart.items() if some[of] & found for x in its if x not in some[of]]:  # fmt: skip
        found |= {x for x in who_has.commits_of(repo, shared) if x}
    _keep(state, about, dict.fromkeys(found, ""), now)
    return found & {*ids}


def _patches(state: Path, repo: Path, ids: Collection[str], now: float | None) -> dict[str, str]:  # fmt: skip
    """What each of them changes, as Git counts it, for those that change something. That never changes, so it is asked once."""
    with migration_view.opened(store(state)) as db:
        known: dict[str, str] = dict(db.execute("SELECT id, said FROM read_ids WHERE about = ?", (_PATCH,)).fetchall()) if db else {}  # fmt: skip
    if new := [x for x in ids if x not in known]:
        raw = parity._patch_ids(repo, new)  # pyright: ignore[reportPrivateUsage]
        said = (row.split() for row in raw.decode().splitlines())
        found = dict.fromkeys(new, "") | {x: patch for patch, x in said}
        _keep(state, _PATCH, found, now)
        known |= found
    return {x: known[x] for x in ids if known[x]}


def _keep(state: Path, about: str, found: Mapping[str, str], now: float | None) -> None:
    if found and now is not None:
        with migration_view.writing(state, store(state), also=_DDL) as db:
            db.executemany("INSERT OR REPLACE INTO read_ids(about, id, said, at) VALUES(?, ?, ?, ?)", [(about, x, said, now) for x, said in found.items()])  # fmt: skip


def _deeper(repo: Path, deep: Collection[tuple[str, str]], ends_at: Mapping[str, Collection[str]]) -> set[tuple[str, str]]:  # fmt: skip
    """Those of these pairs whose first commit lies below one of the ends of the second. Git is asked once for all of them, for what has
    come since the oldest."""
    if not deep:
        return set()
    lows = sorted({low for low, _ in deep})
    base = parity.read(repo, "merge-base", "--octopus", *lows, missing=True).decode().split()  # fmt: skip
    before = parity.read(repo, "rev-parse", f"{base[0]}^@").decode().split() if base else []  # fmt: skip
    since = parity.outside(repo, {end for _, tip in deep for end in ends_at[tip]}, before)  # fmt: skip
    bit = {low: 1 << n for n, low in enumerate(lows)}
    below = dict[str, int]()
    for x in reversed(since):
        below[x] = bit.get(x, 0)
        for parent in since[x]:
            below[x] |= below.get(parent, 0)
    return {(low, tip) for low, tip in deep if any(below.get(end, 0) & bit[low] for end in ends_at[tip])}  # fmt: skip


def answers(state: Path, repo: Path, commits: Sequence[str], below: Sequence[str], words: Sequence[Word], now: float | None, *, lets_in: bool = False, answered: Collection[tuple[str, str]] = (), until: Mapping[str, float] | None = None) -> dict[str, Answer]:  # fmt: skip
    """Who has read each of these commits, or who had by the time that `until` names for it: a repair counts if it was there by then as well.
    If nobody has named a commit, a no counts to another one with its title that isn't here: it was changed on the way to the line. A yes to
    that one never counts for it, because nobody has read what was changed. With no `now` the lookup cache is only read.
    A set of commits is a number here, with one bit for each. For whatever `lets_in` a commit by the answer only a reader that the harness
    has asked says yes, because only there it is known that somebody else has written it. A line that anybody can write still says no, and
    takes back a no of its own. `answered` are the readings of which one repairs the other (`readings.answered`)."""
    until = until or {}
    if short := {x for w in words for one in w.ids for x in one.split("..") if len(x) < 40}:  # fmt: skip
        full = dict(zip(short, who_has.commits_of(repo, [*short]), strict=True))
        words = [w._replace(ids=tuple("..".join(full.get(x) or x for x in one.split("..")) for one in w.ids)) for w in words]  # fmt: skip
    about = _about(repo, commits)
    todo, have = {x for one in about.values() for x in one.came} - about.keys(), {*about}  # fmt: skip
    while todo:
        new = _about(repo, _here(state, repo, todo, now))
        have |= new.keys()
        about |= {x: _About("", ()) for x in todo} | new
        todo = {x for one in new.values() for x in one.came} - about.keys()
    ends = {x for w in words for one in w.ids for x in one.split("..")}
    have |= _here(state, repo, ends, now)
    above, _ = parity.history(repo, [*have], below)
    bit = {x: 1 << n for n, x in enumerate([*reversed(above), *(about.keys() - above.keys())])}  # fmt: skip
    under, line, ends_at = dict[str, int](), dict[str, int](), dict[str, set[str]]()
    for x in reversed(above):
        under[x], ends_at[x] = bit[x], set[str]()
        line[x] = bit[x] | line.get(next(iter(above[x]), ""), 0)
        for parent in above[x]:
            under[x] |= under.get(parent, 0)
            ends_at[x] |= ends_at.get(parent, {parent})

    deep = set[tuple[str, str]]()
    for low, dots, tip in (one.partition("..") for w in words if w.yes for one in w.ids):  # fmt: skip
        if dots and tip in above and low in have and low not in above and low not in ends_at[tip]:  # fmt: skip
            deep.add((low, tip))
    for low, tip in _deeper(repo, deep, ends_at):
        ends_at[tip].add(low)

    def named(w: Word) -> tuple[int, int]:
        """What a word names, and the end of each range that a yes can't count for. Two forms of a piece, `OLD..NEW`, aren't one below
        the other: between them lies what others have made meanwhile. And what was merged into a range has its own reader. If a part of a piece
        is `below` already, its range begins deeper there."""
        its = unclear = 0
        for one in w.ids:
            low, dots, high = one.partition("..")
            tip = high or low
            if not dots or not {low, tip} <= have:
                its |= bit.get(tip, 0) if not dots or not w.yes else 0
                unclear |= bit.get(tip, 0) if dots and w.yes else 0
            elif w.yes and not (
                under.get(tip, 0) & bit.get(low, 0) or low in ends_at.get(tip, ())
            ):
                unclear |= bit.get(tip, 0)
            else:
                its |= (line if w.yes else under).get(tip, 0) & ~under.get(low, 0)
        return its, unclear

    names = {w: named(w) for w in words}
    every = 0
    for its, unclear in names.values():
        every |= its | unclear
    titles: dict[str, list[str]] = defaultdict(list)
    for x, one in _about(repo, [x for x in above if bit[x] & every]).items():
        titles[one.title].append(x)
    came = {c: _came(c, about) for c in commits}
    twins = {c: [x for x in {*came[c], *titles[about[c].title]} - {c} if bit[x] & every] for c in commits}  # fmt: skip
    patch = _patches(state, repo, {x for c, its in twins.items() for x in (c, *its) if its and (x in have or x in above)}, now)  # fmt: skip
    same = {c: [c, *(x for x in its if patch.get(x) and patch.get(x) == patch.get(c))] for c, its in twins.items()}  # fmt: skip
    inside = 0
    for c, its in same.items():
        inside |= under[c] | sum(bit[x] for x in its)
    anew = Counter(about[c].title for c, its in same.items() if len(its) < 2 and not bit[c] & every)  # fmt: skip

    def lies(its: int) -> bool:
        """Whether all of this is in the version, or changed on the way there: then as many commits that nobody has named have the same
        title and a change of their own."""
        rest = its & ~inside
        return not rest or rest.bit_count() <= anew.total() and Counter(name for name, some in titles.items() for x in some if bit[x] & rest) <= anew  # fmt: skip

    present = inside | sum(bit[x] for title in anew for x in titles[title])
    laid: dict[Word, tuple[float, int]] = {}
    for w, (its, unclear) in names.items():
        if not w.yes or not its & present or unclear or not lies(its):
            continue
        if not have.issuperset(x for one in w.ids for x in one.split("..")):
            continue
        ancestors, at = 0, w.at
        for one in w.ids:
            tip = one.rpartition("..")[2]
            ancestors |= under.get(tip, 0)
            at = max(at, until.get(tip, 0))
        laid[w] = at, ancestors
    heirs = _appointed(words, answered)
    out: dict[str, Answer] = {}
    for c, title in ((c, about[c].title) for c in commits):
        ways = {x: "its ID" if x == c else f"the same change as {x[:10]}" for x in same[c]}  # fmt: skip
        ways |= {x: f"laid from {x[:10]}" + (" and changed on the way" if x in have else ", which isn't here to compare") for x in twins[c] if x in came[c] and x not in ways}  # fmt: skip
        found = {w: way for w, (its, _) in names.items() for x, way in reversed(ways.items()) if bit[x] & its}  # fmt: skip
        found |= {w: "the end of a range that doesn't begin below it" for w, (_, end) in names.items() if w not in found and any(bit[x] & end for x in ways)}  # fmt: skip
        end = until.get(c, float("inf"))
        found = {w: way for w, way in found.items() if w.at <= end}
        gone = 0 if found else sum(bit[x] for x in twins[c] if not bit[x] & inside)
        if gone:
            found = {w: "the same title, and changed since then" for w, (its, _) in names.items() if not w.yes and its & gone and w.at <= end}  # fmt: skip
        yes = {w for w in found if w.yes and any(bit[x] & names[w][0] for x in same[c])}
        bases = sum(bit[x] for x in ways) | gone
        upon = {
            w
            for w, (at, ancestors) in laid.items()
            if at <= end and ancestors & bases and names[w][0] & (inside | gone)
        }
        its = _decided(found, yes, upon, lets_in, heirs)
        out[c] = (Answer(NOBODY, "", []) if gone and its.state != NO else its)._replace(title=title)  # fmt: skip
    return out


def _came(commit: str, about: Mapping[str, _About]) -> list[str]:
    """All that it was laid from, through however many steps."""
    found, todo = {commit: None}, [commit]
    while todo:
        todo = [x for one in todo for x in about[one].came if x not in found]
        found |= dict.fromkeys(todo)
    return [*found][1:]


def _appointed(words: Sequence[Word], answered: Collection[tuple[str, str]]) -> dict[str, dict[Address, float]]:  # fmt: skip
    """When each reader first answered a refusal whose points they were given."""
    points = defaultdict[str, list[str]](list)
    for no, go in answered:
        points[_OURS + go].append(_OURS + no)
    heirs = defaultdict[str, dict[Address, float]](dict)
    for w in words:
        if w.yes and w.place in points:
            for no in points[w.place]:
                heirs[no][w.who] = min(w.at, heirs[no].get(w.who, w.at))
    return heirs


def _decided(found: Mapping[Word, str], yes: Collection[Word], laid: Collection[Word], lets_in: bool, heirs: Mapping[str, dict[Address, float]]) -> Answer:  # fmt: skip
    """A refusal needs a later yes covering the commit or a complete repair on top of it."""
    ordered = sorted(found, key=lambda w: (w.at, w))
    nos = [w for w in ordered if not w.yes]
    replies = defaultdict[tuple[Address, str | None, bool], list[Word]](list)
    if nos:
        for w in sorted(laid, key=lambda w: (w.at, w)):
            if w.who[1] and (w in yes or w.unit):
                replies[w.who, None if w in yes else w.unit, _ours(w)].append(w)

    def first(no: Word) -> Word | None:
        """Find the first answer to the commit or the piece. For admission prefer a verdict."""
        eligible: list[Word] = []
        allowed = {**heirs.get(no.place, {}), no.who: no.at}
        for who, start in allowed.items():
            locate = bisect_left if start > no.at else bisect_right
            for scope, asked in product((None, no.unit), (True, False)):
                group = replies.get((who, scope, asked))
                if not group:
                    continue
                i = locate(group, max(no.at, start), key=attrgetter("at"))
                if i < len(group):
                    eligible.append(group[i])
        return min(
            eligible, key=lambda w: (lets_in and not _ours(w), w.at, w), default=None
        )

    repaired: list[Word] = []
    for no in reversed(nos):
        if not (reply := first(no)):
            others = [w for w in ordered if w.yes]
            how = "a yes stands against it" if others else found[no]
            return Answer(LOOK if others else NO, how, [no, *others[-1:]])
        repaired.append(reply)
    if lets_in and not any(_ours(w) for w in (*yes, *repaired)):
        return Answer(NOBODY, "", [])
    if yes:
        last = max(yes, key=lambda w: (w.at, w))
        since = max(repaired, key=lambda w: w.at) if repaired else min(yes, key=lambda w: (w.at, w))  # fmt: skip
        return Answer(YES, found[last], [last, *(w for w in ordered if w != last)], since=since)  # fmt: skip
    if nos:
        return Answer(YES, "a yes to its repair", repaired + nos, since=max(repaired, key=lambda w: w.at))  # fmt: skip
    return Answer(LOOK, found[ordered[0]], ordered) if ordered else Answer(NOBODY, "", [])  # fmt: skip


def _ours(word: Word) -> bool:
    """Whether it is the verdict of a reader that the harness has asked."""
    return word.place.startswith(_OURS)


def clock(at: float) -> str:
    return f"{datetime.fromtimestamp(at, UTC).astimezone(words_.zone()):%d %b %H:%M %Z}"
