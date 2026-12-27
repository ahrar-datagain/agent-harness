"""The places that a message names itself, letter by letter: a file, or a name from the code. For whoever has just got it.

A person's sentence seldom says where something lies, and no sign tells which sentences do: of 107 with which work began one of the five best
places was right in 17 %. What stands in a message as it stands in the code is hardly ever meant otherwise: of 46 orders that named something 41
opened one of these places (docs/where.md). So nothing is guessed here. A name counts only if few places have it, and the answer says where that
is, what it does, and on which way through the program it lies."""

import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import screen, where, where_rank, where_start

MOST: Final = 5
"""So many lines. A pasted report can name thirty things: then the first ones."""
TOKENS: Final = 200
"""So many it has at most. First what the places do is said in fewer letters, then the last places go."""
HEAD: Final = "Named in this message, looked up by a program:"
_NAME: Final = re.compile(r"_|/|\w\.\w|[a-z][A-Z]")
"""What no word of the language looks like. A plain word in backticks (`build`, `certify`) was hardly ever meant as the function with that name."""
_FILE: Final = re.compile(r"\w\.\w{2,4}$")
_HAS: Final = """SELECT n.name, p.name, f.path, f.id, p.id FROM names n JOIN places p ON p.last = n.id JOIN files f ON f.id = p.file
    WHERE n.name IN (SELECT value FROM json_each(?))"""


class _Found(NamedTuple):
    map: int
    file: int
    place: int = 0
    """None if the file itself is named. Then that is what it is called and what it says about itself."""
    path: str = ""
    says: str = ""


def _is(name: str, place: str, path: str) -> bool:
    """`paid_bills` is each place with this name. `bills.paid_bills` is one in a class or in a file that is called `bills`."""
    of, _, _ = name.rpartition(".")
    return not of or f".{place}".endswith(f".{name}") or f"/{path}".rpartition(".")[0].endswith(f"/{of}")  # fmt: skip


def _names(name: str, path: str) -> bool:
    """Whether this is the file that is meant. `path` begins with the repository: `server/src/bills.py` is none of `client`, and somebody can
    write all of the way to it on their disk."""
    return path.endswith(f"/{name}") or f"/{name}".endswith(path)


def _rows(maps: Sequence[where.Map], names: Sequence[str]) -> list[_Found]:
    """What has one of these names, as they come in the message, if it is few enough to say which one is meant."""
    ends = {name.rpartition("/")[2] for name in names if _FILE.search(name)}
    lasts = json.dumps([name.rpartition(".")[2] for name in names if "/" not in name])
    files, places = defaultdict[str, list[tuple[str, _Found]]](list), defaultdict[str, list[tuple[str, str, _Found]]](list)  # fmt: skip
    for n, one in enumerate(maps):
        # harness: allow-loop-io the few repositories of one project, two questions for each
        for file, path, says in one.db.execute("SELECT id, path, says FROM files"):
            if (end := path.rpartition("/")[2]) in ends:
                whole = f"{one.repo.name}/{path}"
                files[end].append((f"/{whole}", _Found(n, file, 0, whole if len(maps) > 1 else path, says)))  # fmt: skip
        # harness: allow-loop-io the second of them
        for last, place, path, file, id_ in one.db.execute(_HAS, (lasts,)):
            places[last].append((place, path, _Found(n, file, id_)))
    named = {name: [one for path, one in files[name.rpartition("/")[2]] if _names(name, path)] for name in names}  # fmt: skip
    near = {(one.map, one.file) for some in named.values() for one in some if len(some) <= where_rank.OWNERS}  # fmt: skip
    found = dict[_Found, None]()
    for name, some in named.items():
        if "/" not in name:
            its = [one for place, path, one in places[name.rpartition(".")[2]] if _is(name, place, path)]  # fmt: skip
            # If the message names a file that has it too, that one is meant.
            some = some + ([one for one in its if (one.map, one.file) in near] or its)
        if len(some) <= where_rank.OWNERS:
            found |= dict.fromkeys(some)
    # Whoever names a file and something in it means that place.
    inside = {(one.map, one.file) for one in found if one.place}
    return [one for one in found if one.place or (one.map, one.file) not in inside][:MOST]  # fmt: skip


def said(root: Path, message: str, wait_s: float) -> str:
    """Empty if it names nothing that is in the map. Whoever calls it says what may go wrong."""
    # What stands in quotation marks is what the program holds or shows: "display_name": "Internal".
    names = [name for name in where_rank.named(message) if _NAME.search(name) and f'"{name}"' not in message]  # fmt: skip
    if not names:
        return ""
    with where.opened(root, wait_s, where.HALF) as maps:
        rows = _rows(maps, sorted(names, key=lambda name: (message.find(name), name)))
        found = where.about(maps, [(one.map, one.place) for one in rows if one.place])
    if not rows:
        return ""
    on = where.ways_at(root, [where.at(one) for one in found])
    for letters in (where.IN_A_LINE, 60, 30, 0):
        places = iter(found)
        lines = [_line(one, next(places) if one.place else None, on, letters) for one in rows]  # fmt: skip
        if where_start.tokens("\n".join([HEAD, *lines])) <= TOKENS:
            break
    while len(lines) > 1 and where_start.tokens("\n".join([HEAD, *lines])) > TOKENS:
        lines.pop()
    return "\n".join([HEAD, *lines])


def _line(one: _Found, place: where.Place | None, on: Mapping[str, list[dict[str, Any]]], letters: int) -> str:  # fmt: skip
    if not place:
        return f"- {screen.name(one.path)}{f': {screen.line(one.says, letters)}' if one.says and letters else ''}"  # fmt: skip
    way = next((f" (step {way['step']} of {way['of']} of {way['way']!r})" for way in on.get(where.at(place), ())), "")  # fmt: skip
    return f"- {where.in_a_line(place, letters)}{way}"
