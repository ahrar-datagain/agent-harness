"""The places that a message names itself, letter by letter: a file, or a name from the code. For whoever has just got it.

A person's sentence seldom says where something lies, and no sign tells which sentences do: of 107 with which work began one of the five best
places was right in 17 %. What stands in a message as it stands in the code is hardly ever meant otherwise: of 46 orders that named something 41
opened one of these places (docs/where.md). So nothing is guessed here. A name counts only if few places have it, and the answer says where that
is, what it does, and on which way through the program it lies."""

import json
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from heapq import merge
from operator import itemgetter
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    reach,
    screen,
    where,
    where_map,
    where_rank,
    where_says,
    where_start,
)

MOST: Final = 5
"""So many lines. A pasted report can name thirty things: then the first ones."""
TOKENS: Final = 200
"""So many it has at most. First what the places do is said in fewer letters, then the last places go."""
HEAD: Final = "Named in this message, looked up by a program:"
_NAME: Final = re.compile(r"_|/|\w\.\w|[a-z][A-Z]")
"""What no word of the language looks like. A plain word in backticks (`build`, `certify`) was hardly ever meant as the function with that name."""
_FILE: Final = re.compile(r"\w\.\w{2,4}$")
_HAS: Final = """SELECT n.name, p.name, f.path, p.a, p.source FROM names n JOIN places p ON p.last = n.id JOIN files f ON f.id = p.file
    WHERE n.name IN (SELECT value FROM json_each(?))
    UNION ALL SELECT '', '', path, 0, exports FROM files WHERE ?
    ORDER BY f.path, p.a, p.name"""


class _Found(NamedTuple):
    map: int
    file: str
    name: str = ""
    line: int = 0
    source: str = ""


def _is(name: str, place: str, path: str) -> bool:
    """`paid_bills` is each place with this name. `bills.paid_bills` is one in a class or in a file that is called `bills`."""
    of, _, _ = name.rpartition(".")
    return not of or f".{place}".endswith(f".{name}") or f"/{path}".rpartition(".")[0].endswith(f"/{of}")  # fmt: skip


def _names(name: str, path: str) -> bool:
    """Whether this is the file that is meant. `path` begins with the repository: `server/src/bills.py` is none of `client`, and somebody can
    write all of the way to it on their disk."""
    return path.endswith(f"/{name}") or f"/{name}".endswith(path)


def _changed(one: where.Map, names: Sequence[str], ends: set[str]) -> Iterator[tuple[str, str, str, int, str]]:  # fmt: skip
    parts = {name.rpartition(".") for name in names if "/" not in name}
    lasts = {last for _, _, last in parts}

    def possible(path: str, text: str, of: str, last: str) -> bool:
        if last not in text:
            return False
        if not of or _is(f"{of}.{last}", "", path):
            return True
        return of in text and (f"{of}.{last}" in text or bool(re.search(rf"\bclass +{re.escape(of)}\b", text)))  # fmt: skip

    for path, text in one.changed.items():
        file = path.rpartition("/")[2] in ends
        if not file:
            if not any(possible(path, text, of, last) for of, _, last in parts):
                continue
            if not any(
                place.name.rpartition(".")[2] in lasts
                for place, _ in reach.read(path, text).places
            ):
                continue
        sources = where_map.sources(path, text)
        if file:
            yield "", "", path, 0, where_says.exports({n: where_says.key(body) for n, (_, body) in sources.items()})  # fmt: skip
        for name, (line, body) in sources.items():
            if (last := name.rpartition(".")[2]) in lasts:
                yield last, name, path, line, where_says.key(body)


def _rows(maps: Sequence[where.Map], names: Sequence[str]) -> list[_Found]:
    """What has one of these names, as they come in the message, if it is few enough to say which one is meant. If the message
    names a file that has it too, that one is meant. Whoever names a file and something in it means that place."""
    ends = {name.rpartition("/")[2] for name in names if _FILE.search(name)}
    lasts = json.dumps([name.rpartition(".")[2] for name in names if "/" not in name])
    files, places = defaultdict[str, list[tuple[str, _Found]]](list), defaultdict[str, list[tuple[str, str, _Found]]](list)  # fmt: skip
    for n, one in enumerate(maps):
        skipped = set(one.pending)
        previous = (row for row in one.db.execute(_HAS, (lasts, bool(ends))) if row[2] not in skipped)  # fmt: skip
        by_location = itemgetter(2, 3, 1)
        changed = sorted(_changed(one, names, ends), key=by_location)
        for last, place, path, line, source in merge(
            previous, changed, key=by_location
        ):
            if last:
                places[last].append((place, path, _Found(n, path, place, line, source)))
            elif (end := path.rpartition("/")[2]) in ends:
                files[end].append((f"/{one.repo.name}/{path}", _Found(n, path, source=source)))  # fmt: skip
    named = {name: [one for path, one in files[name.rpartition("/")[2]] if _names(name, path)] for name in names}  # fmt: skip
    near = {(one.map, one.file) for some in named.values() for one in some if len(some) <= where_rank.OWNERS}  # fmt: skip
    found = dict[_Found, None]()
    for name, some in named.items():
        if "/" not in name:
            its = [one for place, path, one in places[name.rpartition(".")[2]] if _is(name, place, path)]  # fmt: skip
            some = some + ([one for one in its if (one.map, one.file) in near] or its)
        if len(some) <= where_rank.OWNERS:
            found |= dict.fromkeys(some)
    inside = {(one.map, one.file) for one in found if one.name}
    return [one for one in found if one.name or (one.map, one.file) not in inside][:MOST]  # fmt: skip


def _places(maps: Sequence[where.Map], rows: Sequence[_Found]) -> list[where.Place]:
    callers: dict[int, dict[tuple[str, str], list[tuple[str, str, int]]]] = {}
    docs: dict[int, where_says.Names] = {}
    for n, one in enumerate(maps):
        wanted = {(x.file, x.name): x.source for x in rows if x.map == n}
        docs[n] = where_says.lookup(one.sentences, wanted, note=True)
        missing = {k for k in wanted if k[1] and k not in docs[n]}
        if missing:
            callers[n] = where.callers(one, missing)
    return [where.Place(maps[x.map].repo.name if len(maps) > 1 else "", x.file, x.name, x.line, x.line, docs[x.map].get((x.file, x.name), ""), [], callers.get(x.map, {}).get((x.file, x.name), []), "") for x in rows]  # fmt: skip


def said(root: Path, message: str, wait_s: float) -> str:
    """Empty if it names nothing that is in the map. Whoever calls it says what may go wrong. What stands in quotation marks is
    what the program holds or shows, so it counts as no name."""
    names = [name for name in where_rank.named(message) if _NAME.search(name) and f'"{name}"' not in message]  # fmt: skip
    if not names:
        return ""
    with where.opened(root, wait_s, where.HALF, named=True) as maps:
        rows = _rows(maps, sorted(names, key=lambda name: (message.find(name), name)))
        found = _places(maps, rows)
    if not found:
        return ""
    on = where.ways_at(root, [where.at(one) for one in found if one.name])
    for letters in (where.IN_A_LINE, 60, 30, 0):
        lines = [_line(place, on, letters) for place in found]
        if where_start.tokens("\n".join([HEAD, *lines])) <= TOKENS:
            break
    while len(lines) > 1 and where_start.tokens("\n".join([HEAD, *lines])) > TOKENS:
        lines.pop()
    return "\n".join([HEAD, *lines])


def _line(place: where.Place, on: Mapping[str, list[dict[str, Any]]], letters: int) -> str:  # fmt: skip
    if not place.name:
        path = f"{place.repo}/{place.path}" if place.repo else place.path
        return f"- {screen.name(path)}{f': {screen.line(place.doc, letters)}' if place.doc and letters else ''}"  # fmt: skip
    way = next((f" (step {way['step']} of {way['of']} of {way['way']!r})" for way in on.get(where.at(place), ())), "")  # fmt: skip
    return f"- {where.in_a_line(place, letters)}{way}"
