"""The parts of a program, found from the links between its files, and that they stay the same parts tomorrow.

`group` is the way of Louvain (Blondel and others, 2008): each file goes to the group that it has more to do with than chance says,
then the groups go together in the same way. It is done once. From then on a file stays where it is, and what is new is put
somewhere (`go_on`), because a person learns the picture by heart. A program is grouped anew only if its parts have become clearly
worse than what one would find today, and then `match` finds those of before again by the files that they share. Nothing here
reads a file, asks Git or a model."""

import math
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Final

type Links = dict[tuple[str, str], float]
"""How much the first file uses the second one."""
type Around = dict[str, dict[str, float]]
type Parts = dict[int, set[str]]

FEWEST, MOST = 9, 16
"""So many parts a person can take in at a look. A small program has fewer."""
_ROOM: Final = 4
"""So many more are left for a part that has to be divided."""
SMALLEST: Final = 0.02
"""What is a smaller share of the lines goes to the part that it has most to do with."""
ALONE: Final = 0.1
THIRD: Final = 1 / 3
CLEARLY: Final = 0.2
STILL_RIGHT: Final = 0.8
WIDE: Final = 0.1
"""A part with more of the lines says which subjects are in it."""
LARGE: Final = 0.25
"""A part with more of the lines swallows the program: for most wishes the picture then says no more than "in the large one"."""
DIVIDED: Final = 0.3
"""From this modularity on what hangs together inside a part is no accident (Newman and Girvan, 2004)."""


def around(links: Links, files: Iterable[str]) -> Around:
    """How much two files have to do with each other, whoever uses whom. A file that everybody uses counts little for each."""
    all_ = defaultdict[str, float](float)
    for (one, other), much in links.items():
        all_[one] += much
        all_[other] += much
    found: Around = {file: {} for file in sorted(files)}
    for (one, other), much in sorted(links.items()):
        y = much / math.sqrt(all_[one] * all_[other])
        found[one][other] = found[other][one] = found[one].get(other, 0.0) + y
    return found


def groups(near: Around, fine: float) -> list[set[str]]:
    """Groups in which more hangs together than chance says. `fine`: the higher, the smaller. Always in the same order, so the
    same program has the same groups on every machine."""
    names = list(near)
    group = {n: {name} for n, name in enumerate(names)}
    number = {name: n for n, name in enumerate(names)}
    links = {number[one]: {number[other]: much for other, much in row.items()} for one, row in near.items()}  # fmt: skip
    # What lies inside a group already, twice as each line has two ends.
    inside = dict.fromkeys(links, 0.0)
    while True:
        weight = {n: sum(row.values()) + inside[n] for n, row in links.items()}
        whole = sum(weight.values())
        if not whole:
            break
        of = {n: n for n in links}
        total = dict(weight)
        moved = True
        # Each turn makes the sum better, but the last digits could go round in a circle.
        for _ in range(100):
            if not moved:
                break
            moved = False
            for n, row in links.items():
                pull = defaultdict[int, float](float)
                for other, much in row.items():
                    pull[of[other]] += much
                was = of[n]
                total[was] -= weight[n]
                chance = fine * weight[n] / whole
                best, most = was, pull[was] - chance * total[was]
                for to in sorted(pull):
                    if (worth := pull[to] - chance * total[to]) > most + 1e-12:
                        best, most = to, worth
                total[best] += weight[n]
                of[n], moved = best, moved or best != was
        if len(set(of.values())) == len(links):
            break
        together: dict[int, set[str]] = defaultdict(set)
        lines: dict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))
        inner = defaultdict[int, float](float)
        for n, row in links.items():
            together[of[n]] |= group[n]
            inner[of[n]] += inside[n]
            for other, much in row.items():
                if of[other] == of[n]:
                    inner[of[n]] += much
                else:
                    lines[of[n]][of[other]] += much
        group = dict(together)
        links = {n: dict(lines[n]) for n in group}
        inside = {n: inner[n] for n in group}
    return list(group.values())


def _pull(near: Around, some: Collection[str], to: Collection[str]) -> float:
    return sum(much for file in some for other, much in near[file].items() if other in to)  # fmt: skip


@dataclass(eq=False)
class _Group:
    lines: int
    first: str
    files: set[str]


def _large(near: Around, size: Mapping[str, int], groups: list[set[str]], floor: float = 0) -> list[set[str]]:  # fmt: skip
    """What is small goes to the group that it hangs on most. What hangs on nothing stays out. How large each group is stands beside it:
    a large program begins with thousands of them, and to add all of that up again for each took two minutes."""
    whole = sum(size.values())
    floor = floor or SMALLEST * whole
    rows = [_Group(sum(size[file] for file in some), min(some), some) for some in groups]  # fmt: skip
    # A lone script or migration is no part, unless it is a good share of the whole.
    rows = [row for row in rows if len(row.files) > 1 or near[row.first] or row.lines >= ALONE * whole]  # fmt: skip
    of = {file: row for row in rows for file in row.files}
    done: list[_Group] = []
    while rows:
        rows.sort(key=lambda row: (row.lines, row.first))
        row = rows.pop(0)
        if row.lines >= floor:
            done.append(row)
            continue
        pulls = defaultdict[int, float](float)
        for file in row.files:
            for other, much in near[file].items():
                pulls[id(of[other])] += much
        to = max((*rows, *done), key=lambda one: pulls.get(id(one), 0.0), default=row)
        if to is not row and pulls.get(id(to), 0.0) > 0:
            to.files |= row.files
            to.lines, to.first = to.lines + row.lines, min(to.first, row.first)
            of |= dict.fromkeys(row.files, to)
    return [row.files for row in done]


def group(near: Around, size: Mapping[str, int]) -> list[set[str]]:
    """The parts of a program that nobody has divided yet, the largest first."""

    def cut(fine: float) -> list[set[str]]:
        return _large(near, size, groups(near, fine))

    fine = 1.0
    found = cut(fine)
    while len(found) < FEWEST and fine < 2.4:
        fine += 0.2
        found = max(found, cut(fine), key=lambda some: (len(some) <= MOST, len(some)))
    while len(found) > MOST and fine > 0.3:
        fine -= 0.1
        found = cut(fine)
    while len(found) > MOST - _ROOM and swallows(size, found) and fine > 0.3:
        fine -= 0.1
        found = cut(fine)
    # A folder of scripts that have nothing to do with each other, for example: then only the folders say what belongs together.
    whole, held = sum(size.values()), {file for some in found for file in some}
    left = _folders(near.keys() - held, size)
    if sum(_lines(size, some) for some in left) > LARGE * whole:
        found += [some for some in left if not found or _lines(size, some) >= SMALLEST * whole][: MOST - len(found)]  # fmt: skip
    parts = divide(near, size, dict(enumerate(found)), len(found))
    return sorted(parts.values(), key=lambda some: (-_lines(size, some), min(some)))


def _lines(size: Mapping[str, int], some: Iterable[str]) -> int:
    return sum(size[file] for file in some)


def swallows(size: Mapping[str, int], parts: Iterable[Collection[str]]) -> bool:
    return max((_lines(size, some) for some in parts), default=0) > LARGE * sum(size.values())  # fmt: skip


def divide(near: Around, size: Mapping[str, int], parts: Parts, next_: int) -> Parts:
    """Of a part that swallows the program the largest subjects become parts of their own, as long as there are not too many. The subject that the
    others hang on most stays with the rest, and keeps the number. All other parts stay as they are."""
    parts, whole = dict(parts), sum(size.values())
    for n in sorted(parts, key=lambda n: (-_lines(size, parts[n]), n)):
        room = MOST - len(parts)
        if _lines(size, parts[n]) <= LARGE * whole or room < 1:
            break
        found = subjects(near, size, {*parts[n]})
        of = {file: at for at, some in enumerate(found) for file in some}
        hangs = [sum(much for file in some for other, much in near[file].items() if of.get(other, at) != at) for at, some in enumerate(found)]  # fmt: skip
        core = max(range(len(found)), key=lambda at: (hangs[at], -at), default=0)
        out = [some for at, some in enumerate(found) if at != core and _lines(size, some) >= SMALLEST * whole]  # fmt: skip
        parts |= dict(enumerate(out[:room], next_))
        next_ += len(out[:room])
        parts[n] = parts[n].difference(*out[:room])
    return parts


def subjects(near: Around, size: Mapping[str, int], some: Collection[str]) -> list[set[str]]:  # fmt: skip
    """What a part consists of, by the links that it has in itself, the largest first. Empty if they don't divide it clearly."""
    inner = {file: {other: much for other, much in near[file].items() if other in some} for file in sorted(some)}  # fmt: skip
    lines = {file: size[file] for file in inner}
    found = _large(inner, lines, groups(inner, 1.0), SMALLEST / 2 * sum(size.values()))
    found.sort(key=lambda one: (-_lines(size, one), min(one)))
    return found if len(found) > 1 and quality(inner, found) >= DIVIDED else []


def _folders(near: Iterable[str], size: Mapping[str, int]) -> list[set[str]]:
    """The files by their folder, the largest ones."""
    found = defaultdict[str, set[str]](set)
    for file in near:
        found[file.rpartition("/")[0]].add(file)
    return sorted(found.values(), key=lambda some: (-_lines(size, some), min(some)))


def _homes(left: Collection[str], of: Mapping[str, int]) -> dict[str, int]:
    """For files that nothing hangs on: the part that has most of their folder. But where most files of a folder are like that,
    such as old migrations, they are no part of anything, and a part would only look large by them."""
    there: dict[str, Counter[int]] = defaultdict(Counter[int])
    alone = Counter(file.rpartition("/")[0] for file in left)
    for file, part in of.items():
        there[file.rpartition("/")[0]][part] += 1
    found: dict[str, int] = {}
    for file in left:
        folder = file.rpartition("/")[0]
        by_part = there[folder]
        if by_part.total() >= alone[folder]:
            found[file] = min(by_part.items(), key=lambda row: (-row[1], row[0]))[0]
    return found


def settle(near: Around, parts: Parts) -> None:
    """Each file that is in no part goes to the one that it has most to do with, or else to that of its folder. If neither says
    anything, it stays out and is counted."""
    of = {file: part for part, some in parts.items() for file in some}
    left = [file for file in near if file not in of]
    while left:
        put: dict[str, int] = {}
        for file in left:
            pull = defaultdict[int, float](float)
            for other, much in near[file].items():
                if other in of:
                    pull[of[other]] += much
            if pull:
                put[file] = min(pull.items(), key=lambda row: (-row[1], row[0]))[0]
        if not put:
            break
        of |= put
        left = [file for file in left if file not in put]
    of |= _homes(left, of)
    for file, part in of.items():
        parts[part].add(file)


def _belong(near: Around, parts: Parts) -> None:
    """A file that has clearly more to do with another part goes there, such as one whose work has changed. Clearly: by a good
    share of all its links more than chance says. So nothing moves to and fro, and a picture that was right stays as it is."""
    of = {file: part for part, some in parts.items() for file in some}
    weight = {file: sum(row.values()) for file, row in near.items()}
    whole = sum(weight.values()) or 1.0
    total = {part: sum(weight[file] for file in some) for part, some in parts.items()}
    for file in sorted(of):
        pull = defaultdict[int, float](float)
        for other_, much in near[file].items():
            if other_ in of:
                pull[of[other_]] += much
        was = of[file]
        chance = weight[file] / whole
        worth: dict[int, float] = {part: pull[part] - chance * (total[part] - weight[file] * (part == was)) for part in {*pull, was}}  # fmt: skip
        to = min(worth.items(), key=lambda row: (-row[1], row[0]))[0]
        if worth[to] > worth[was] + CLEARLY * weight[file] and len(parts[was]) > 1:
            parts[was].remove(file)
            parts[to].add(file)
            total[was] -= weight[file]
            total[to] += weight[file]
            of[file] = to


def quality(near: Around, parts: Iterable[Collection[str]]) -> float:
    """How much more hangs together inside the parts than chance says (modularity, Newman)."""
    whole = sum(much for row in near.values() for much in row.values()) or 1.0
    return sum(_pull(near, some, some) / whole - (sum(sum(near[file].values()) for file in some) / whole) ** 2 for some in parts)  # fmt: skip


def go_on(near: Around, size: Mapping[str, int], before: Parts, next_: int) -> Parts:
    """The parts of a later commit. A file that was there stays in its part, unless it clearly belongs to another one. Files that
    are new and have more to do with each other than with the rest are a new part, if they are not too few. If the parts have
    become a good deal worse than what one would find today, they are found anew, and `match` keeps what can be kept."""
    floor = SMALLEST * sum(size.values())

    def remaining(parts: Parts) -> Parts:
        return {n: some for n, some in parts.items() if some and _lines(size, some) >= floor / 4}  # fmt: skip

    parts = remaining({n: some & near.keys() for n, some in before.items()})
    old = {file for some in parts.values() for file in some}
    fresh = {file: {other: much for other, much in row.items() if other not in old} for file, row in near.items() if file not in old}  # fmt: skip
    for some in groups(fresh, 1.0) if fresh else []:
        if len(parts) < MOST and sum(size[file] for file in some) >= floor and _pull(near, some, some) > _pull(near, some, old):  # fmt: skip
            parts[next_] = some
            next_ += 1
    settle(near, parts)
    _belong(near, parts)
    left = remaining(parts)
    if len(left) < len(parts):
        parts = left
        settle(near, parts)
    now = group(near, size)
    no_room = len(parts) >= MOST and swallows(size, parts.values()) and not swallows(size, now)  # fmt: skip
    if not parts or no_room or quality(near, parts.values()) < STILL_RIGHT * quality(near, now):  # fmt: skip
        parts = match(parts, now, next_)
        settle(near, parts)
    return divide(near, size, parts, max([next_, *(n + 1 for n in parts)]))


def other(then: Collection[str], now: Collection[str]) -> float:
    """How much of a part has changed since it was named. Deleted files count as gone."""
    whole = max(len(then), len(now), 1)
    return (whole - len(set(then).intersection(now))) / whole


def match(before: Parts, groups: Iterable[Collection[str]], next_: int) -> Parts:
    """The new groups with the numbers of before. The two that share most belong together first. What shares nothing that
    is worth it is a new part and gets the next free number."""
    new = [set(some) for some in groups]
    pairs = sorted((-len(some & was), part, n) for n, some in enumerate(new) for part, was in before.items() if some & was)  # fmt: skip
    found: dict[int, int] = {}
    for shared, part, n in pairs:
        if n not in found and part not in found.values() and -shared * 2 > min(len(before[part]), len(new[n])):  # fmt: skip
            found[n] = part
    for n in range(len(new)):
        if n not in found:
            found[n] = next_
            next_ += 1
    return {found[n]: some for n, some in enumerate(new)}
