import json
import math
import re
import sqlite3
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from operator import mul
from typing import Final, NamedTuple

from harness_core import where_map
from harness_core.where_map import apart

WEIGHTS: Final = {
    **{"text": 2.0, "name": 1.0, "path": 1.0, "has": 2.0},
    **{"past": 2.0, "fresh": 3.0, "near": 2.0, "long": 0.25},
    "exact": 3.0,
}
_LENGTH: Final = tuple(WEIGHTS).index("long")
_WITHIN_FILE: Final = 1.5
_LOOKED: Final = 400
_BEGIN: Final = 60
_ON, _KEPT = 0.45, 300
_LINKS: Final = 30
OWNERS: Final = 4
_NAMESAKES: Final = 40
_PERHAPS: Final = 0.2
_USERS: Final = 400
_COMMITS: Final = 40
_MOST_WORDS: Final = 48
_FILES: Final = 8
_EACH: Final = 40
_HIGH: Final = 10
_SECOND: Final = 0.5
_NEXT: Final = 0.5

_NO_WORD: Final = frozenset(
    "the a an and or of to in on for with is are be was were it its that this these those as at by from not no nothing if when then"
    " than so what which who whom whose how where there here one two all each every any some only also more most less into onto over"
    " under out up down again still has have had do does did can could may might must shall should will would say says said get gets"
    " got make makes made give gives given take takes taken new old use uses used".split()
)
_EXACT: Final = re.compile(r"[\w$./@\[\]()-]*[A-Za-z_$][\w$./@\[\]()-]*")


class Hit(NamedTuple):
    map: int
    place: int
    file: int
    worth: float
    within: float


def words(wish: str) -> list[str]:
    found = (one.lower() for one in where_map.WORD.findall(apart(wish)))
    return [w for w in dict.fromkeys(found) if len(w) > 1 and w not in _NO_WORD]


def named(wish: str) -> set[str]:
    quoted = {one for text in re.findall(r"`([^`\n]+)`", wish) for one in _EXACT.findall(text)}
    plain = {one.strip("./()-") for one in _EXACT.findall(wish)}
    looks = {one for one in plain if re.search(r"_|/|[a-z][A-Z]|\w\.[a-z]{2,4}$", one)}
    return {one.strip("./()") for one in quoted | looks if len(one) > 3}


class _Map:
    def __init__(self, db: sqlite3.Connection, asked: Sequence[str], wish: str) -> None:
        self.db = db
        self.all: int = db.execute("SELECT count(*) FROM places").fetchone()[0]
        self.has, telling = self._has(asked)
        self.match = " OR ".join(f'"{w}"' for w in telling)
        self.signs: dict[str, dict[int, float]] = {
            "text": self._fits(""),
            "name": self._fits("name"),
            "path": self._fits("path"),
            "past": self._past(),
        }
        self.exact = self._exact(names) if (names := named(wish)) else self._paired(asked)
        self.fresh = {f: 10 / (9 + n) for f, n in db.execute("SELECT f.id, min(t.commit_) FROM touched t JOIN files f USING(path) GROUP BY f.id")}

    def _has(self, asked: Sequence[str]) -> tuple[dict[int, float], list[str]]:
        at = defaultdict[str, list[int]](list)
        for index, i in self.db.execute(
            "SELECT q.key, w.rowid FROM json_each(?) q CROSS JOIN words w WHERE words MATCH q.value",
            (json.dumps([f'"{w}"' for w in asked]),),
        ):
            at[asked[int(index)]].append(i)
        rare = {w: where_map.weight(self.all, len(ids)) for w, ids in at.items() if ids}
        telling = sorted(rare, key=lambda w: (-rare[w], w))[:_MOST_WORDS]
        whole = sum(rare[w] for w in telling) or 1.0
        found = defaultdict[int, float](float)
        for w in telling:
            for i in at[w]:
                found[i] += rare[w] / whole
        return found, telling

    def _fits(self, column: str) -> dict[int, float]:
        if not self.match:
            return {}
        match = f"{column} : ({self.match})" if column else self.match
        rows = self.db.execute("SELECT rowid, -bm25(words) AS fits FROM words WHERE words MATCH ? ORDER BY fits DESC, rowid LIMIT ?", (match, _LOOKED))
        return dict(rows)

    def _past(self) -> dict[int, float]:
        if not self.match:
            return {}
        rows = self.db.execute(
            "WITH alike AS (SELECT rowid AS id, bm25(told) AS fits FROM told WHERE told MATCH ? ORDER BY fits, rowid LIMIT ?)"
            " SELECT f.id, a.fits, (SELECT count(*) FROM touched o WHERE o.commit_ = a.id)"
            " FROM alike a JOIN touched t ON t.commit_ = a.id JOIN files f ON f.path = t.path",
            (self.match, _COMMITS),
        )
        found = defaultdict[int, float](float)
        for file, fits, many in rows:
            found[file] += fits * fits / math.sqrt(many)
        return found

    def _exact(self, named: Iterable[str]) -> dict[int, float]:
        found: dict[int, float] = {}
        some = {end for one in named for end in (one, one.rpartition(".")[2], one.rpartition("/")[2])}
        for i, name in self.db.execute(
            "SELECT p.id, p.name FROM json_each(?) w CROSS JOIN names n ON n.name = w.value CROSS JOIN places p ON p.last = n.id",
            (json.dumps(sorted(some)),),
        ):
            found[i] = 1.0 if name in named else 0.7
        files = [
            f for f, path in self.db.execute("SELECT id, path FROM files") if path in named or any(path.endswith("/" + one) for one in named if "." in one)
        ]
        for (i,) in self.db.execute(
            "SELECT id FROM places WHERE file IN (SELECT value FROM json_each(?))",
            (json.dumps(files[:_FILES]),),
        ):
            found[i] = max(found.get(i, 0.0), 0.5)
        return found

    def _paired(self, asked: Sequence[str]) -> dict[int, float]:
        if len(asked) < 2:
            return {}
        rows = self.db.execute(
            "WITH terms AS (SELECT value FROM json_each(?))"
            " SELECT p.id FROM files f CROSS JOIN names m ON m.id=f.module CROSS JOIN places p ON p.file=f.id CROSS JOIN names n ON n.id=p.last"
            " WHERE lower(m.name) IN terms AND n.defined <= ? AND lower(trim(n.name,'_')) IN terms AND lower(trim(n.name,'_')) <> lower(m.name)",
            (json.dumps(asked), _NAMESAKES),
        )
        return {i: 1.0 for (i,) in rows}

    def begin(self, top: Mapping[str, float]) -> dict[int, float]:
        text, past = self.signs["text"], self.signs["past"]
        file = self._files(text)
        worth = {i: x / top["text"] + 0.3 * past.get(file[i], 0.0) / top["past"] for i, x in text.items()}
        worth |= {i: worth.get(i, 0.0) + x for i, x in self.exact.items()}
        return dict(sorted(worth.items(), key=lambda row: (-row[1], row[0]))[:_BEGIN])

    def ask(self, ids: Iterable[int]) -> None:
        self.db.execute("CREATE TEMP TABLE IF NOT EXISTS some(id INTEGER PRIMARY KEY)")
        self.db.execute("DELETE FROM some")
        self.db.execute("INSERT INTO some SELECT value FROM json_each(?)", (json.dumps(list(ids)),))

    def _files(self, ids: Iterable[int]) -> dict[int, int]:
        self.ask(ids)
        return dict(self.db.execute("SELECT id, file FROM some JOIN places USING(id)"))

    def links(self, ids: Collection[int]) -> dict[int, list[tuple[int, float]]]:
        self.ask(ids)
        found: dict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))
        for i, j, used, owners, sure in self.db.execute(
            f"SELECT a.id, b.id, n.used, n.defined, {where_map.SURE} FROM some s CROSS JOIN places a ON a.id = s.id CROSS JOIN uses u ON u.place = a.id"
            " CROSS JOIN names n ON n.id = u.name AND n.defined BETWEEN 1 AND ?1 CROSS JOIN places b ON b.last = n.id WHERE a.id <> b.id"
            f" UNION ALL SELECT b.id, a.id, n.used, n.defined, {where_map.SURE} FROM some s CROSS JOIN places b ON b.id = s.id CROSS JOIN names n ON n.id = b.last"
            " AND n.defined BETWEEN 1 AND ?1 AND n.used <= ?2 CROSS JOIN uses u ON u.name = n.id CROSS JOIN places a ON a.id = u.place WHERE a.id <> b.id",
            (_NAMESAKES, _USERS),
        ):
            if sure:
                found[i][j] += where_map.weight(self.all, used)
            elif owners <= OWNERS:
                found[i][j] += _PERHAPS * where_map.weight(self.all, used) / owners
        return {i: sorted(found[i].items(), key=lambda one: (-one[1], one[0]))[:_LINKS] for i in ids}

    def spread(self, begin: Mapping[int, float]) -> dict[int, float]:
        whole = sum(begin.values()) or 1.0
        first = {i: x / whole for i, x in begin.items()}
        step = defaultdict[int, float](float, {i: (1 - _ON) * x for i, x in first.items()})
        for i, links in self.links(first.keys()).items():
            much = sum(w for _, w in links)
            for j, w in links:
                step[j] += _ON * first[i] * w / much
        return dict(sorted(step.items(), key=lambda row: (-row[1], row[0]))[:_KEPT])


def signs(maps: Sequence[sqlite3.Connection], wish: str) -> Iterator[tuple[int, int, int, tuple[float, ...]]]:
    asked = words(wish)
    some = [_Map(db, asked, wish) for db in maps]
    top = {name: max((x for one in some for x in one.signs[name].values()), default=0.0) or 1.0 for name in ("text", "name", "path", "past")}
    near = [one.spread(one.begin(top)) for one in some]
    top["near"] = max((x for one in near for x in one.values()), default=0.0) or 1.0
    for n, (one, around) in enumerate(zip(some, near, strict=True)):
        past = one.signs["past"]
        best = sorted(past, key=lambda f: (-past[f], f))[:_FILES]
        one.ask({*one.signs["text"], *one.signs["name"], *around, *one.exact})
        for i, file, size in one.db.execute(
            f"SELECT id, file, size FROM some JOIN places USING(id) UNION SELECT id, file, size FROM places WHERE file IN ({','.join('?' * len(best))})",
            best,
        ):
            by_words = (one.signs[name].get(i, 0.0) / top[name] for name in ("text", "name", "path"))
            yield (
                n,
                i,
                file,
                (
                    *(*by_words, one.has.get(i, 0.0)),
                    *(past.get(file, 0.0) / top["past"], one.fresh.get(file, 0.0)),
                    *(around.get(i, 0.0) / top["near"], math.log1p(size)),
                    one.exact.get(i, 0.0),
                ),
            )


def together(maps: Sequence[sqlite3.Connection], wishes: Sequence[str], most: int) -> list[Hit]:
    worth = defaultdict[tuple[int, int], float](float)
    places = defaultdict[tuple[int, int], dict[int, Hit]](dict)
    for wish in wishes:
        fits = defaultdict[tuple[int, int], list[Hit]](list)
        for hit in order(maps, wish, _LOOKED):
            fits[hit.map, hit.file].append(hit)
        much = {at: some[0].worth + _SECOND * sum(hit.worth for hit in some[1:2]) for at, some in fits.items()}
        for n, at in enumerate(sorted(much, key=lambda at: (-much[at], at))[:_EACH]):
            worth[at] += 1 / (_HIGH + n)
            for hit in fits[at]:
                had = places[at].get(hit.place)
                places[at][hit.place] = hit._replace(within=hit.within + (had.within if had else 0.0))
    found: list[Hit] = []
    for at, some in places.items():
        best = sorted(some.values(), key=lambda hit: (-hit.within, hit.place))
        found += [hit._replace(worth=worth[at] * _NEXT**n) for n, hit in enumerate(best)]
    return sorted(found, key=lambda hit: (-hit.worth, hit.map, hit.place))[:most]


def order(maps: Sequence[sqlite3.Connection], wish: str, most: int) -> list[Hit]:
    worth = tuple(WEIGHTS.values())
    extra = _WITHIN_FILE - WEIGHTS["long"]
    found: list[Hit] = []
    for n, i, file, some in signs(maps, wish):
        score = sum(map(mul, worth, some))
        found.append(Hit(n, i, file, score, score + extra * some[_LENGTH]))
    return sorted(found, key=lambda hit: (-hit.worth, hit.map, hit.place))[:most]
