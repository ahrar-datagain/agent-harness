import json
import re
import sqlite3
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
from harness_core.leak.repository import OID, lines
from harness_core.neighbours import Row
from harness_core.neighbours_list import READ, READ_BEFORE
from harness_core.threads import Address

DAY: Final = 86_400
EACH_S: Final = 50
KEPT_S: Final = 30 * DAY
SHOWN_S: Final = 5
LATE_S: Final = 900
YES: Final = "yes"
NO: Final = "no"
LOOK: Final = "look"
NOBODY: Final = "nobody"
_PATCH: Final = "patch-id"
_OURS: Final = "reading "
_PICKED: Final = re.compile(r"cherry picked from commits? (?:[0-9a-f]{40}\.\.)?([0-9a-f]{40})")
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
    order: readings.Assignment | tuple[()] = ()

    def row(self) -> list[Any]:
        return [*self[:4], int(self.yes), json.dumps(self.ids), self.at, neighbours_list.join(self.who), self.model]


_WORDS: Final = "SELECT place, line, nth, unit, yes, ids, at, who, model FROM read_words"


def _word(row: Sequence[Any], machine: str = "") -> Word:
    place, line, nth, unit, yes, ids, at, who, model = row
    return Word(place, line, nth, unit, bool(yes), tuple(json.loads(ids)), at, neighbours.address(who), model, machine)


def store(state: Path) -> Path:
    return state / "readings" / "words.sqlite3"


def look(state: Path, here: str, now: float, *, at_once: bool = False) -> None:
    at = store(state)
    with migration_view.opened(at) as db:
        kept: Row = migration_view.kept(db, "cursor") if db else {}
    before: Row = kept.get("cursor", {"at": now - older_read.WATCHED_S})
    if 0 <= now - before["at"] < EACH_S and not at_once:
        return
    before = {**before, "at": min(before["at"], now) - ("span" not in before) * SHOWN_S}
    texts, cursor = older_read.messages(here, before, now, ("READY",))
    new = _readings(state, before["at"] if kept else 0)
    for one in (one for one in texts if not one.first):
        own, model = one.reader[1] == one.thread, f"{one.provider} {one.model}".strip()
        new += [Word(one.id, *w, one.at, one.reader, model) for w in read_words.said(one.text) if own or not w.yes]
    with migration_view.writing(state, at, also=_DDL) as db:
        had = db.execute("SELECT count(*) FROM read_words").fetchone()
        db.executemany(
            "INSERT OR IGNORE INTO read_words(place, line, nth, unit, yes, ids, at, who, model) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)", [w.row() for w in new]
        )
        news = had != db.execute("SELECT count(*) FROM read_words").fetchone()
        db.execute("DELETE FROM read_words WHERE at < ?", (now - KEPT_S,))
        db.execute("DELETE FROM read_ids WHERE at < ?", (now - KEPT_S,))
        of = migration_view.kept(db, "of").get("of", 0) + bool(news)
        behind = f"it is still reading what was said since {clock(cursor['at'])}" if cursor["at"] < now else ""
        neighbours_list.keep(db, now, cursor=cursor, of=of, why=behind)


def _readings(state: Path, since: float) -> list[Word]:
    from harness_core import review_replacement

    with migration_view.opened(readings.store(state)) as db:
        ask = "SELECT id, ended, unit, state, base, tip, reader, model FROM readings WHERE ended > ? AND state IN ('go', 'fix')"
        rows = db.execute(ask, (since - 60,)).fetchall() if db else []
        orders = readings.orders(db, [x[0] for x in rows]) if db else {}
    replacements = review_replacement.retained(state, [row[0] for row in rows])
    return [
        verdict(id_, at, unit, said, base, tip, neighbours.address(reader), model, orders.get(id_, (0, "", ()))[2])
        for id_, at, unit, said, base, tip, reader, model in rows
        if said != readings.GO or replacements.get(id_) != "invalid"
    ]


def verdict(id_: str, at: float, unit: str, state: str, base: str, tip: str, reader: Address, model: str, also: Sequence[str] = ()) -> Word:
    ids = (f"{base}..{tip}" if base else tip, *(also if state == readings.GO else ()))
    return Word(f"{_OURS}{id_}", 1, 0, unit[: read_words.UNIT], state == readings.GO, ids, at, reader, model.replace("/", " ", 1))


def _valid(words: Sequence[Word], replacements: Mapping[str, str]) -> list[Word]:
    return [w for w in words if not w.yes or not _ours(w) or replacements.get(w.place.removeprefix(_OURS)) != "invalid"]


def _retained(state: Path, words: Sequence[Word]) -> dict[str, str]:
    from harness_core import review_replacement

    return review_replacement.retained(state, {w.place.removeprefix(_OURS) for w in words if _ours(w)})


def _refused_sources(state: Path, replacements: Mapping[str, str], refused: Collection[str]) -> dict[str, str]:
    from harness_core import review_replacement

    check = [id_ for id_ in refused if replacements.get(id_) == "invalid"]
    if not check:
        return {}
    with migration_view.opened(readings.store(state)) as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='readings'").fetchone():
            return {}
        ask = """SELECT r.id, r.own, r.began, r.halted, r.base, r.repo, r.reader, r.target, r.model, r.at
                   FROM json_each(?) k CROSS JOIN readings r ON r.id = k.value WHERE r.state = 'fix'"""
        db.row_factory = sqlite3.Row
        rows: list[Row] = [dict(row) for row in db.execute(ask, (json.dumps(check),))]
        for row in rows:
            row["target"] = json.loads(row["target"])
        review_replacement.verify(db, rows)
    return {row["id"]: row["replacement"] for row in rows if row.get("replacement") not in (None, "invalid")}


def _assignments(state: Path, words: Sequence[Word], replacements: Mapping[str, str]) -> Row:
    kept = {w.place.removeprefix(_OURS): w for w in words if _ours(w)}
    if not kept:
        return {}
    with migration_view.opened(readings.store(state)) as db:
        if db is None:
            return {}
        ask = """SELECT r.id, thread, lead, repo, at, ended, unit, state, base, tip, reader, model
                   FROM json_each(?) k CROSS JOIN readings r ON r.id = k.value
                  WHERE r.state IN ('go','fix') AND r.at > 0 AND r.ended >= r.at"""
        orders = readings.orders(db, kept.keys())
        found: Row = {}
        for id_, thread, lead, repo, at, ended, unit, state_, base, tip, reader, model in db.execute(ask, (json.dumps(list(kept)),)):
            if not (thread and repo and unit and unit == kept[id_].unit and all(neighbours.address(lead)) and all(neighbours.address(reader))):
                continue
            also = orders.get(id_, (0, "", ()))[2]
            if kept[id_] == verdict(id_, ended, unit, state_, base, tip, neighbours.address(reader), model, also):
                found[id_] = [thread, lead, repo, at, replacements.get(id_, "")]
        return found


def _assigned(words: Sequence[Word], orders: Row, machine: str, shift: float = 0) -> list[Word]:
    result = list[Word]()
    for w in words:
        if w.unit and w.ids and _ours(w) and (order := orders.get(id_ := w.place.removeprefix(_OURS))):
            thread, lead, repo, at, replacement = order
            if 0 < at <= w.at and all(neighbours.address(lead)) and all(w.who) and re.fullmatch("[0-9a-f]{8}", id_):
                tip = w.ids[0].rpartition("..")[2]
                past = readings.Assignment(
                    id_, (machine, thread), neighbours.address(lead), repo, w.unit, tip, readings.GO if w.yes else readings.FIX, at, w.at, shift, replacement
                )
                w = w._replace(order=past)
        result.append(w._replace(at=w.at + shift) if shift else w)
    return result


def everywhere(state: Path, of: str, now: float) -> dict[str, Row]:
    from harness_core import review_replacement

    with migration_view.opened(store(state)) as db:
        if db is None:
            return {}
        kept, midnight = migration_view.kept(db, "of", "why"), now // DAY * DAY
        why = str(kept.get("why", ""))
        verdicts = {place.removeprefix(_OURS): yes for place, yes in db.execute("SELECT place, yes FROM read_words WHERE place GLOB 'reading *'")}
        replacements = review_replacement.retained(state, verdicts.keys())
        refused = _refused_sources(state, replacements, [id_ for id_, yes in verdicts.items() if not yes])
        if of == (of := f"assigned {midnight:.0f} {kept.get('of', 0)} {neighbours_list.digest([replacements, refused])} {why}".strip()):
            return {}
        rows = _valid([_word(row) for row in db.execute(_WORDS)], replacements)
    orders = _assignments(state, rows, replacements | refused)
    said: dict[bool, Row] = {part: {"words": [], "assignments": {}} for part in (True, False)}
    for w in rows:
        w = w if older_read.safe(w.unit) else w._replace(unit="")
        with suppress(ValueError, TypeError):
            part = said[w.at >= midnight]
            part["words"].append(neighbours_list.said_of(w.row()))
            if w.unit and _ours(w) and (id_ := w.place.removeprefix(_OURS)) in orders:
                part["assignments"][id_] = orders[id_]
    if lost := len(rows) - len(said[True]["words"]) - len(said[False]["words"]):
        why = why or f"{lost} words can't be passed on"
    return {READ: {"of": of, "why": why, **said[True]}, READ_BEFORE: said[False]}


def fails(state: Path, exc: Exception, now: float) -> None:
    code = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    with migration_view.writing(state, store(state), also=_DDL) as db:
        neighbours_list.keep(db, now, why=f"its messages can't be read ({code})")


def hears(state: Path, now: float) -> None:
    for ask in (partial(look, state, threads.machine(), now, at_once=True), partial(readings.look_all, state, now)):
        try:
            ask()
        except (*neighbours.broken(), TypeError, LookupError) as exc:
            fails(state, exc, now)


def known(state: Path, now: float) -> tuple[list[Word], list[str]]:
    words, silent = heard(state, now)
    return words, [f"{one.name}: {one.why}" for one in silent]


def validated(words: Sequence[Word], reads: readings.Known) -> list[Word]:
    return _valid(words, {r.id: r.replacement for r in reads.readings if r.replacement == "invalid"})


def with_verdicts(words: Sequence[Word], reads: readings.Known) -> list[Word]:
    words = validated(words, reads)
    there = {x.place for x in words}
    its = (
        verdict(x.id, x.ended or x.when, x.unit, x.state, x.base, x.tip, x.reader, x.model, x.also)
        for x in reads.readings
        if x.state == readings.FIX or x.state == readings.GO and x.replacement != "invalid"
    )
    separate = reads.separate() | {w.ids[0].rpartition("..")[2] for w in words if _ours(w) and w.ids}
    all_ = sorted([*words, *(x for x in its if x.place not in there)], key=lambda x: x.at)
    return [w._replace(ids=(w.ids[0], *(x for x in w.ids[1:] if x not in separate))) if _ours(w) and len(w.ids) > 1 else w for w in all_]


class Silent(NamedTuple):
    machine: str
    name: str
    why: str
    itself: bool = False


def heard(state: Path, now: float) -> tuple[list[Word], list[Silent]]:
    here, missing, words = threads.machine(), list[Silent](), list[Word]()
    with migration_view.opened(store(state)) as db:
        kept: Row = migration_view.kept(db, "cursor", "why") if db else {}
        words += [_word(row) for row in db.execute(_WORDS)] if db else []
    replacements = _retained(state, words)
    words = _valid(words, replacements)
    refused = _refused_sources(state, replacements, [w.place.removeprefix(_OURS) for w in words if not w.yes and _ours(w)])
    words = _assigned(words, _assignments(state, words, replacements | refused), here)
    last = kept.get("cursor", {}).get("at", 0.0)
    if why := kept.get("why") or ("" if now - last < LATE_S else f"it has not looked since {clock(last)}" if last else "it has never looked"):
        missing.append(Silent(here, "this machine", why, itself=True))
    names: dict[str, tuple[str, float]] = {}
    said: dict[str, dict[str, str]] = defaultdict(dict)
    refused: Row = {}
    with neighbours.opened(state) as db:
        if db is None:
            missing.append(Silent("", "the other machines", "this one has met none"))
        else:
            names = {id_: (name, at) for id_, name, at in db.execute("SELECT id, name, heard FROM machines")}
            refused = migration_view.kept(db, "refused").get("refused", {})
            ask = "SELECT name, problem FROM lines WHERE id = '' AND problem <> ''"
            missing += [Silent("", name, why) for name, why in db.execute(ask) if "no threads" not in why]
        for part in neighbours_list.parts(db, READ, READ_BEFORE) if db else ():
            said[part.machine][part.name] = part.said.get("why", "")
            if part.machine != here:
                name = names.get(part.machine, (part.machine, 0))[0]
                remote = [_word(row, name) for row in part.said["words"]]
                words += _assigned(remote, part.said.get("assignments", {}), part.machine, part.shift)
    for id_, (name, at) in names.items():
        if id_ == here:
            continue
        if now - at > LATE_S:
            missing.append(Silent(id_, name, f"not heard since {clock(at)}"))
        elif refused.get(id_, {}).keys() & {READ, READ_BEFORE}:
            missing.append(Silent(id_, name, "what was said there can't be read here"))
        elif said[id_].keys() != {READ, READ_BEFORE}:
            missing.append(Silent(id_, name, "its harness doesn't tell yet what was said there"))
        elif why := said[id_][READ]:
            missing.append(Silent(id_, name, why, itself=True))
    return sorted(words, key=lambda w: w.at), missing


class Answer(NamedTuple):
    state: str
    how: str
    words: list[Word]
    title: str = ""
    since: Word | None = None


class _About(NamedTuple):
    title: str
    came: tuple[str, ...]


def asked(repo: Path, names: Sequence[str]) -> tuple[list[str], list[str]]:
    ranges = [name.split("..", 1) for name in names if ".." in name]
    ends = who_has.commits_of(repo, [x for both in ranges for x in both])
    single = who_has.commits_of(repo, [name for name in names if ".." not in name])
    if not all([*ends, *single]):
        raise HarnessError("commit_unknown")
    lows, found = ends[::2], dict[str, None]()
    for low, high in zip(lows, ends[1::2], strict=True):
        found |= dict.fromkeys(reversed(parity.history(repo, [high], [low])[0]))
    if single:
        base = parity.read(repo, "merge-base", "--octopus", *single, missing=True).decode().strip()
        up = parity.read(repo, "rev-list", "--parents", "-1", base) if base else b""
        lows += up.decode().split()[1:]
    if len({*lows}) > 1:
        lows = parity.read(repo, "merge-base", "--octopus", *lows, missing=True).decode().split()
    return [*(found | dict.fromkeys(single))], lows


def _about(repo: Path, ids: Collection[str]) -> dict[str, _About]:
    raw = parity.read(repo, "log", "--no-walk=unsorted", "--stdin", "--format=%H%x00%s%x00%B%x01", data=lines([*ids])) if ids else b""
    rows = [x.strip("\n").split("\0") for x in raw.decode(errors="replace").split("\1")]
    return {row[0]: _About(row[1], tuple(_PICKED.findall(row[2]))) for row in rows if len(row) == 3}


def _commits(repo: Path, asked: dict[str, str]) -> dict[str, str]:
    if not asked:
        return {}
    data = lines([f"{query} {n}" for n, query in enumerate(asked.values())])
    raw = parity.read(repo, "cat-file", "--batch-check=%(rest) %(objectname) %(objecttype)", "--buffer", data=data)
    rows = raw.decode("ascii", "replace").split("\n")
    if rows.pop() or len(rows) != len(asked):
        raise HarnessError("leak_git_failed", detail={"reason": "eof"})
    found = dict[str, str]()
    for n, (name, query) in enumerate(asked.items()):
        row = rows[n]
        if row in (f"{query} missing", f"{query} ambiguous"):
            continue
        index, _, result = row.partition(" ")
        oid, _, kind = result.partition(" ")
        if index != str(n) or not OID.fullmatch(oid) or kind not in ("commit", "tree", "blob", "tag"):
            raise HarnessError("leak_git_failed", detail={"reason": "protocol"})
        if kind == "commit":
            found[name] = oid
    return found


def _here(state: Path, repo: Path, ids: Collection[str], now: float | None) -> set[str]:
    found = _commits(repo, {x: x for x in ids if OID.fullmatch(x)})
    return {x for x, oid in found.items() if x == oid}


def _patches(state: Path, repo: Path, ids: Collection[str], now: float | None, *, cache: bool = True) -> dict[str, str]:
    if not ids:
        return {}
    known = dict[str, str]()
    if cache:
        with migration_view.opened(store(state)) as db:
            if db and db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'read_ids'").fetchone():
                known = dict(db.execute("SELECT id, said FROM read_ids WHERE about = ?", (_PATCH,)))
    if new := [x for x in ids if x not in known]:
        raw = parity._patch_ids(repo, new)  # pyright: ignore[reportPrivateUsage]
        said = (row.split() for row in raw.decode().splitlines())
        found = dict.fromkeys(new, "") | {x: patch for patch, x in said}
        if cache:
            _keep(state, _PATCH, found, now)
        known |= found
    return {x: known[x] for x in ids if known[x]}


def _keep(state: Path, about: str, found: Mapping[str, str], now: float | None) -> None:
    if found and now is not None:
        with migration_view.writing(state, store(state), also=_DDL) as db:
            db.executemany("INSERT OR REPLACE INTO read_ids(about, id, said, at) VALUES(?, ?, ?, ?)", [(about, x, said, now) for x, said in found.items()])


def _deeper(repo: Path, deep: Collection[tuple[str, str]], ends_at: Mapping[str, Collection[str]]) -> set[tuple[str, str]]:
    if not deep:
        return set()
    lows = sorted({low for low, _ in deep})
    base = parity.read(repo, "merge-base", "--octopus", *lows, missing=True).decode().split()
    before = parity.read(repo, "rev-parse", f"{base[0]}^@").decode().split() if base else []
    since = parity.outside(repo, {end for _, tip in deep for end in ends_at[tip]}, before)
    bit = {low: 1 << n for n, low in enumerate(lows)}
    below = dict[str, int]()
    for x in reversed(since):
        below[x] = bit.get(x, 0)
        for parent in since[x]:
            below[x] |= below.get(parent, 0)
    return {(low, tip) for low, tip in deep if any(below.get(end, 0) & bit[low] for end in ends_at[tip])}


def answers(
    state: Path,
    repo: Path,
    commits: Sequence[str],
    below: Sequence[str],
    words: Sequence[Word],
    now: float | None,
    *,
    lets_in: bool = False,
    answered: Collection[tuple[str, str]] = (),
    until: Mapping[str, float] | None = None,
    cache_patches: bool = True,
) -> dict[str, Answer]:
    until = until or {}
    if short := {x for w in words for one in w.ids for x in one.split("..") if len(x) < 40}:
        full = _commits(repo, {x: f"{x}^{{commit}}" for x in short})
        words = [w._replace(ids=tuple("..".join(full.get(x) or x for x in one.split("..")) for one in w.ids)) for w in words]
    about = _about(repo, commits)
    todo, have = {x for one in about.values() for x in one.came} - about.keys(), {*about}
    while todo:
        new = _about(repo, _here(state, repo, todo, now))
        have |= new.keys()
        about |= {x: _About("", ()) for x in todo} | new
        todo = {x for one in new.values() for x in one.came} - about.keys()
    ends = {x for w in words for one in w.ids for x in one.split("..")}
    have |= _here(state, repo, ends, now)
    above, _ = parity.history(repo, [*have], below)
    bit = {x: 1 << n for n, x in enumerate([*reversed(above), *(about.keys() - above.keys())])}
    under, line, ends_at = dict[str, int](), dict[str, int](), dict[str, set[str]]()
    for x in reversed(above):
        under[x], ends_at[x] = bit[x], set[str]()
        line[x] = bit[x] | line.get(next(iter(above[x]), ""), 0)
        for parent in above[x]:
            under[x] |= under.get(parent, 0)
            ends_at[x] |= ends_at.get(parent, {parent})

    deep = set[tuple[str, str]]()
    for low, dots, tip in (one.partition("..") for w in words if w.yes for one in w.ids):
        if dots and tip in above and low in have and low not in above and low not in ends_at[tip]:
            deep.add((low, tip))
    for low, tip in _deeper(repo, deep, ends_at):
        ends_at[tip].add(low)

    def named(w: Word) -> tuple[int, int]:
        its = unclear = 0
        for one in w.ids:
            low, dots, high = one.partition("..")
            tip = high or low
            if not dots or not {low, tip} <= have:
                its |= bit.get(tip, 0) if not dots or not w.yes else 0
                unclear |= bit.get(tip, 0) if dots and w.yes else 0
            elif w.yes and not (under.get(tip, 0) & bit.get(low, 0) or low in ends_at.get(tip, ())):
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
    twins = {c: [x for x in {*came[c], *titles[about[c].title]} - {c} if bit[x] & every] for c in commits}
    compare = {x for c, its in twins.items() for x in (c, *its) if its and (x in have or x in above)}
    patch = _patches(state, repo, compare, now, cache=cache_patches)
    same = {c: [c, *(x for x in its if patch.get(x) and patch.get(x) == patch.get(c))] for c, its in twins.items()}
    inside = 0
    for c, its in same.items():
        inside |= under[c] | sum(bit[x] for x in its)
    anew = Counter(about[c].title for c, its in same.items() if len(its) < 2 and not bit[c] & every)

    def lies(its: int) -> bool:
        rest = its & ~inside
        return not rest or rest.bit_count() <= anew.total() and Counter(name for name, some in titles.items() for x in some if bit[x] & rest) <= anew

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
        ways = {x: "its ID" if x == c else f"the same change as {x[:10]}" for x in same[c]}
        ways |= {
            x: f"laid from {x[:10]}" + (" and changed on the way" if x in have else ", which isn't here to compare")
            for x in twins[c]
            if x in came[c] and x not in ways
        }
        found = {w: way for w, (its, _) in names.items() for x, way in reversed(ways.items()) if bit[x] & its}
        found |= {w: "the end of a range that doesn't begin below it" for w, (_, end) in names.items() if w not in found and any(bit[x] & end for x in ways)}
        end = until.get(c, float("inf"))
        found = {w: way for w, way in found.items() if w.at <= end}
        gone = 0 if found else sum(bit[x] for x in twins[c] if not bit[x] & inside)
        if gone:
            found = {w: "the same title, and changed since then" for w, (its, _) in names.items() if not w.yes and its & gone and w.at <= end}
        yes = {w for w in found if w.yes and any(bit[x] & names[w][0] for x in same[c])}
        bases = sum(bit[x] for x in ways) | gone
        upon = {w for w, (at, ancestors) in laid.items() if at <= end and ancestors & bases and names[w][0] & (inside | gone)}
        its = _decided(found, yes, upon, lets_in, heirs)
        out[c] = (Answer(NOBODY, "", []) if gone and its.state != NO else its)._replace(title=title)
    return out


def _came(commit: str, about: Mapping[str, _About]) -> list[str]:
    found, todo = {commit: None}, [commit]
    while todo:
        todo = [x for one in todo for x in about[one].came if x not in found]
        found |= dict.fromkeys(todo)
    return [*found][1:]


def _appointed(words: Sequence[Word], answered: Collection[tuple[str, str]]) -> dict[str, dict[Address, float]]:
    points = defaultdict[str, list[str]](list)
    for no, go in answered:
        points[_OURS + go].append(_OURS + no)
    heirs = defaultdict[str, dict[Address, float]](dict)
    for w in words:
        if w.yes and w.place in points:
            for no in points[w.place]:
                heirs[no][w.who] = min(w.at, heirs[no].get(w.who, w.at))
    return heirs


def _decided(found: Mapping[Word, str], yes: Collection[Word], laid: Collection[Word], lets_in: bool, heirs: Mapping[str, dict[Address, float]]) -> Answer:
    ordered = sorted(found, key=lambda w: (w.at, w))
    nos = [w for w in ordered if not w.yes]
    replies = defaultdict[tuple[Address, str | None, bool], list[Word]](list)
    if nos:
        for w in sorted(laid, key=lambda w: (w.at, w)):
            if w.who[1] and (w in yes or w.unit):
                replies[w.who, None if w in yes else w.unit, _ours(w)].append(w)

    def first(no: Word) -> Word | None:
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
        return min(eligible, key=lambda w: (lets_in and not _ours(w), w.at, w), default=None)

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
        since = max(repaired, key=lambda w: w.at) if repaired else min(yes, key=lambda w: (w.at, w))
        return Answer(YES, found[last], [last, *(w for w in ordered if w != last)], since=since)
    if nos:
        return Answer(YES, "a yes to its repair", repaired + nos, since=max(repaired, key=lambda w: w.at))
    return Answer(LOOK, found[ordered[0]], ordered) if ordered else Answer(NOBODY, "", [])


def _ours(word: Word) -> bool:
    return word.place.startswith(_OURS)


def clock(at: float) -> str:
    return f"{datetime.fromtimestamp(at, UTC).astimezone(words_.zone()):%d %b %H:%M %Z}"
