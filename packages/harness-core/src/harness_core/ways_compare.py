"""What is different between what two versions of a program have put out, without anybody having said what is right.

The old version has gone the same way twice or more. Where its own runs differ, the place is noise: this field, this word in this
line, never the whole file. At such a place anything of the same kind passes, but an empty answer instead of a number does not.
Every place is counted in the first run of the old version, so a line that is new above it moves nothing.

What the harness can't compare it says (`Compared.unread`), and what differs nearly everywhere from run to run too (`restless`)."""

import json
import re
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Final, NamedTuple, cast

from harness_core.ways_read import Blob, Lines, Num, Plain, read

type Place = tuple[Any, ...]
type Files = Mapping[str, bytes | Blob]

GONE: Final = None
"""Stands for the side on which there is nothing."""
CUT: Final = 160
EMPTY: Final = "(an empty line)"
_PAIRED: Final = 6_000
"""So many comparisons of one line with another are made to find out which belong together. Beyond that they go in order."""
_LOOKED: Final = 250_000
_ALIKE: Final = 0.45

_WORD: Final = re.compile(r"\w+(?:[.:+/@%#~\\-]+\w+|,\d+)*(?:-+|={1,2}(?!\S))?|[^\w\s]")
"""A word begins and ends with a letter or a number, so a full stop behind it is another one. A path, a time and an amount are one."""
_WITH_DIGIT: Final = re.compile(r"[\w-]*\d[\w-]*")
_HEX: Final = re.compile(r"[0-9a-fA-F]{7,}")
_ID: Final = re.compile(r"(?=\w*\d)(?:[0-9a-f]{7,64}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})", re.I)  # fmt: skip


class Change(NamedTuple):
    place: Place
    old: str | None
    new: str | None
    # A piece of what stands around it, for whoever reads it.
    around: tuple[str, str] = ("", "")


MOVED: Final = "stands somewhere else"


class Difference(NamedTuple):
    """One thing that is different, however often it occurs."""

    file: str
    # In words, such as `rows[*].total`. Empty for a line of a text.
    where: str
    old: str | None
    new: str | None
    times: int = 1

    def line(self) -> str:
        place = f"{self.file} {self.where}".strip()
        many = f" ({self.times:,} times)" if self.times > 1 else ""
        if self.new == MOVED:
            return f"{place}: “{self.old}” {MOVED}{many}"
        if self.old is None:
            return f"{place}: new: “{self.new}”{many}"
        if self.new is None:
            return f"{place}: gone: “{self.old}”{many}"
        return f"{place}: “{self.old}” → “{self.new}”{many}"


@dataclass(frozen=True)
class Compared:
    differences: list[Difference]
    # Ids and check sums that are others. Nobody can say of one alone whether it's right.
    ids: list[Difference] = field(default_factory=list[Difference])
    # What came once and not a second time.
    once: list[Difference] = field(default_factory=list[Difference])
    # Files that differ, and nobody can say in what.
    unread: list[str] = field(default_factory=list[str])
    # Files that come out differently nearly everywhere, whatever the version is.
    restless: list[str] = field(default_factory=list[str])
    files: int = 0


def template(text: str) -> str:
    """What stays of a text if its numbers and ids are others."""
    return _WITH_DIGIT.sub("0", text)


# --- which belongs to which ------------------------------------------------------------------------------------------


type Stretch = tuple[int, int, int, int]


def _stretches(a: Sequence[str], b: Sequence[str]) -> Iterator[Stretch]:
    """Where the two differ, as `a[i:j]` against `b[k:m]`."""
    todo: list[Stretch] = [(0, len(a), 0, len(b))]
    while todo:
        i, j, k, m = todo.pop()
        while i < j and k < m and a[i] == b[k]:
            i, k = i + 1, k + 1
        while i < j and k < m and a[j - 1] == b[m - 1]:
            j, m = j - 1, m - 1
        if i == j and k == m:
            continue
        if i == j or k == m:
            yield i, j, k, m
            continue
        if fixed := _anchors(a, b, i, j, k, m):
            parts: list[Stretch] = []
            for x, y in fixed:
                parts.append((i, x, k, y))
                i, k = x + 1, y + 1
            parts.append((i, j, k, m))
            todo.extend(reversed(parts))
        elif (j - i) * (m - k) <= _LOOKED:
            match = SequenceMatcher(None, a[i:j], b[k:m], autojunk=False)
            for tag, i1, i2, j1, j2 in match.get_opcodes():
                if tag != "equal":
                    yield i + i1, i + i2, k + j1, k + j2
        else:
            yield i, j, k, m


def _anchors(
    a: Sequence[str], b: Sequence[str], i: int, j: int, k: int, m: int
) -> list[tuple[int, int]]:
    """What stands on each side exactly once, in the longest order that both have."""
    ones, twos = Counter(a[i:j]), Counter(b[k:m])
    there = {b[y]: y for y in range(k, m) if twos[b[y]] == 1}
    pairs = [(x, there[a[x]]) for x in range(i, j) if ones[a[x]] == 1 and a[x] in there]
    ends: list[int] = []
    piles: list[int] = []
    before: list[int] = []
    for at, (_, y) in enumerate(pairs):
        pile = bisect_left(ends, y)
        before.append(piles[pile - 1] if pile else -1)
        if pile == len(ends):
            ends.append(y)
            piles.append(at)
        else:
            ends[pile], piles[pile] = y, at
    out: list[tuple[int, int]] = []
    at = piles[-1] if piles else -1
    while at >= 0:
        out.append(pairs[at])
        at = before[at]
    return out[::-1]


def _alike(a: Counter[str], b: Counter[str]) -> float:
    every = a.total() + b.total()
    return 2 * (a & b).total() / every if every else 1.0


def _pairs(
    a: Sequence[str], b: Sequence[str]
) -> Iterator[tuple[int | None, int | None]]:
    """Members that are not the same but belong together, and those that are only on one side."""
    if len(a) * len(b) > _PAIRED or not a or not b:
        both = min(len(a), len(b))
        yield from ((x, x) for x in range(both))
        yield from ((x, None) for x in range(both, len(a)))
        yield from ((None, y) for y in range(both, len(b)))
        return
    words = [[Counter(_WORD.findall(template(one))) for one in side] for side in (a, b)]
    # The best way through, from the end.
    best = [[0.0] * (len(b) + 1) for _ in range(len(a) + 1)]
    near = [[0.0] * len(b) for _ in a]
    for x in reversed(range(len(a))):
        for y in reversed(range(len(b))):
            alike = _alike(words[0][x], words[1][y])
            near[x][y] = alike if alike >= _ALIKE else -1.0
            best[x][y] = max(
                best[x + 1][y], best[x][y + 1], near[x][y] + best[x + 1][y + 1]
            )
    x = y = 0
    while x < len(a) and y < len(b):
        if near[x][y] > 0 and best[x][y] == near[x][y] + best[x + 1][y + 1]:
            yield x, y
            x, y = x + 1, y + 1
        elif best[x][y] == best[x + 1][y]:
            yield x, None
            x += 1
        else:
            yield None, y
            y += 1
    yield from ((one, None) for one in range(x, len(a)))
    yield from ((None, one) for one in range(y, len(b)))


# --- the changes from one to the other -------------------------------------------------------------------------------


def _said(value: Any) -> str:
    """As a person reads it."""
    if isinstance(value, Lines):
        return "\n".join(value)
    if isinstance(value, Blob):
        return value.why
    if isinstance(value, str):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


class Known(NamedTuple):
    """What the runs of the old version have shown about its lists. It only helps to find what belongs together."""

    # Those whose order is another one each time.
    loose: frozenset[Place] = frozenset()
    # For each list the words and fields that are others each time: for a line by what stays of it, for the rest under "".
    vary: Mapping[Place, Mapping[str, set[Any]]] = {}


def changes(a: Any, b: Any, loose: Known, at: Place = ()) -> Iterator[Change]:
    if type(a) is str and type(b) is str:
        if "\n" in a or "\n" in b:
            # A text within an answer.
            yield from _in_list(Lines(a.split("\n")), Lines(b.split("\n")), loose, at)
        else:
            yield from _in_line(a, b, at)
    elif isinstance(a, dict) and isinstance(b, dict):
        one, two = cast(dict[str, Any], a), cast(dict[str, Any], b)
        for key in one:
            if key in two:
                yield from changes(one[key], two[key], loose, (*at, key))
            else:
                yield Change((*at, key), _said(one[key]), GONE)
        for key in two:
            if key not in one:
                yield Change((*at, key), GONE, _said(two[key]))
    elif isinstance(a, list) and isinstance(b, list) and isinstance(a, Lines) == isinstance(b, Lines):  # fmt: skip
        yield from _in_list(cast(list[Any], a), cast(list[Any], b), loose, at)
    elif isinstance(a, Num) and isinstance(b, Num):
        if a != b:
            yield Change((*at, ("w", 0)), str(a), str(b))
    elif a != b or type(cast(Any, a)) is not type(cast(Any, b)):
        yield Change(at, _said(cast(Any, a)), _said(cast(Any, b)))


def _keys(those: Sequence[Any]) -> list[str]:
    return [one if type(one) is str else json.dumps(one, ensure_ascii=False) for one in those]  # fmt: skip


def _by_kind(keys: Sequence[str]) -> list[int]:
    return sorted(range(len(keys)), key=lambda i: (template(keys[i]), keys[i]))


def _blank(one: Any, key: str, vary: Mapping[str, set[Any]]) -> str:
    """The key of a member without what is something else each time."""
    if type(one) is str:
        if not (those := vary.get(template(one))):
            return key
        return " ".join("0" if i in those else word for i, word in enumerate(_WORD.findall(one)))  # fmt: skip
    if not (paths := vary.get("")) or not isinstance(one, (dict, list)):
        return key
    copy: Any = json.loads(key)
    for path in paths:
        inside: Any = copy
        for step in path[:-1]:
            inside = inside[step] if _has(inside, step) else {}
        if _has(inside, path[-1]):
            inside[path[-1]] = 0
    return json.dumps(copy, ensure_ascii=False)


def _has(inside: Any, step: Any) -> bool:
    if isinstance(inside, dict):
        return step in inside
    return isinstance(inside, list) and isinstance(step, int) and step < len(cast(list[Any], inside))  # fmt: skip


def _in_list(a: list[Any], b: list[Any], loose: Known, at: Place) -> Iterator[Change]:
    ones, twos = _keys(a), _keys(b)
    if ones == twos:
        return
    first, second = range(len(a)), range(len(b))
    if at in loose.loose:
        first, second = _by_kind(ones), _by_kind(twos)
        ones, twos = [ones[i] for i in first], [twos[i] for i in second]
    whole = ones, twos
    if vary := loose.vary.get(at):
        ones = [_blank(a[first[i]], key, vary) for i, key in enumerate(ones)]
        twos = [_blank(b[second[i]], key, vary) for i, key in enumerate(twos)]

    def alike(i: int, j: int, k: int) -> Iterator[Change]:
        for x in range(j - i):
            if whole[0][i + x] != whole[1][k + x]:
                here = first[i + x]
                yield from changes(a[here], b[second[k + x]], loose, (*at, here))

    done = 0, 0
    for i, j, k, m in [*_stretches(ones, twos), (len(a), len(a), len(b), len(b))]:
        yield from alike(done[0], i, done[1])
        done = i, k
        kinds = [template(x) for x in ones[i:j]], [template(x) for x in twos[k:m]]
        for x1, x2, y1, y2 in [*_stretches(*kinds), (j - i, j - i, m - k, m - k)]:
            # Up to here only numbers and ids are others.
            yield from alike(done[0], i + x1, done[1])
            done = i + x2, k + y2
            yield from _apart(
                [(first[i + x], a[first[i + x]]) for x in range(x1, x2)],
                [b[second[k + y]] for y in range(y1, y2)],
                first[i + x1] if i + x1 < len(first) else len(a),
                loose,
                at,
                text=isinstance(a, Lines),
            )


def _apart(
    old: list[tuple[int, Any]],
    new: list[Any],
    before: int,
    loose: Known,
    at: Place,
    *,
    text: bool,
) -> Iterator[Change]:
    """Members that are not alike. Lines that are only on one side and follow each other are one change."""
    gone: list[str] = []
    came: list[str] = []
    since = before

    def flush() -> Iterator[Change]:
        if gone:
            yield Change((*at, (since, "gone")), "\n".join(gone), GONE)
        if came:
            yield Change((*at, (since, "new")), GONE, "\n".join(came))
        gone.clear()
        came.clear()

    pairs = _pairs(_keys([one for _, one in old]), _keys(new))
    for x, y in pairs:
        if x is not None and y is not None:
            yield from flush()
            yield from changes(old[x][1], new[y], loose, (*at, old[x][0]))
            since = old[x][0] + 1
            continue
        if not gone and not came and x is not None:
            since = old[x][0]
        if x is not None:
            gone.append(_said(old[x][1]))
        elif y is not None:
            came.append(_said(new[y]))
        if not text:
            yield from flush()
    yield from flush()


def _in_line(a: str, b: str, at: Place) -> Iterator[Change]:
    if a == b:
        return
    ones, twos = list(_WORD.finditer(a)), list(_WORD.finditer(b))
    words = [one[0] for one in ones], [two[0] for two in twos]
    if words[0] == words[1]:
        yield Change((*at, "spaces"), a, b, (_around(a, 0, 0), _around(b, 0, 0)))
        return
    if len(words[0]) == len(words[1]):
        cuts = [(i, i + 1, i, i + 1) for i, (x, y) in enumerate(zip(*words, strict=True)) if x != y]  # fmt: skip
    else:
        cuts = list(_stretches(*words))
    for i, j, k, m in cuts:
        yield Change(
            (*at, ("w", i, j)),
            " ".join(words[0][i:j]) or GONE,
            " ".join(words[1][k:m]) or GONE,
            (_piece(a, ones, i, j), _piece(b, twos, k, m)),
        )


def _piece(text: str, words: Sequence[re.Match[str]], i: int, j: int) -> str:
    start = words[i].start() if i < len(words) else len(text)
    return _around(text, start, words[j - 1].end() if j > i else start)


def _around(text: str, start: int, end: int) -> str:
    left = max(0, start - 60)
    right = min(len(text), max(end + 60, left + CUT))
    return (("…" if left else "") + text[left:right] + ("…" if right < len(text) else "")).strip()  # fmt: skip


# --- noise -----------------------------------------------------------------------------------------------------------


def _loose(trees: Sequence[Any], at: Place = ()) -> Iterator[Place]:
    """The lists that hold the same in each run of the old version, but in another order."""
    first = trees[0]
    if isinstance(first, dict) and all(isinstance(one, dict) for one in trees):
        for key in cast(dict[str, Any], first):
            if all(key in one for one in trees):
                yield from _loose([one[key] for one in trees], (*at, key))
    elif isinstance(first, list) and all(isinstance(one, list) for one in trees):
        size = len(cast(list[Any], first))
        sides = [[template(key) for key in _keys(one)] for one in trees]
        if any(one != sides[0] for one in sides) and all(
            sorted(one) == sorted(sides[0]) for one in sides
        ):
            yield at
        elif not isinstance(first, Lines) and all(len(one) == size for one in trees):
            for i in range(size):
                if isinstance(first[i], (dict, list)):
                    yield from _loose([one[i] for one in trees], (*at, i))


def _kind(word: str) -> str:
    if any(ch.isdigit() for ch in word) or _HEX.fullmatch(word):
        return "number"
    return "word" if any(ch.isalpha() for ch in word) else "mark"


def _words(place: Place) -> range | None:
    """Which words of a line this place is about, if it is about words."""
    last = (
        cast(tuple[Any, ...], place[-1]) if place and type(place[-1]) is tuple else ()
    )
    if not last or last[0] != "w":
        return None
    return range(int(last[1]), max(int(last[-1]), int(last[1]) + 1))


class _Noise:
    """The places at which the old version differs from itself, and what it said there."""

    def __init__(self) -> None:
        self.words: dict[Place, dict[int, set[str | None]]] = defaultdict(lambda: defaultdict(set))  # fmt: skip
        self.places: dict[Place, set[str | None]] = defaultdict(set)
        # Members that are not there each time.
        self.absent: set[Place] = set()

    def vary(self, tree: Any) -> dict[Place, dict[str, set[Any]]]:
        """The same by lists: which words of such a line, and which fields of such a member."""
        out: dict[Place, dict[str, set[Any]]] = defaultdict(lambda: defaultdict(set))
        whole = [place for place in self.places if place and not isinstance(place[-1], tuple)]  # fmt: skip
        for place, words in [*self.words.items(), *((place, None) for place in whole)]:
            inside: Any = tree
            for depth, step in enumerate(place):
                if isinstance(step, int) and type(inside) in (list, Lines):
                    at, rest = place[:depth], place[depth + 1 :]
                    if rest:
                        out[at][""].add(rest)
                    elif words and type(line := inside[step]) is str:
                        out[at][template(line)] |= words.keys()
                if not _has(inside, step):
                    break
                inside = inside[step]
        return out

    def add(self, change: Change) -> None:
        last: Any = change.place[-1] if change.place else None
        if type(last) is tuple and last[-1] == "gone":
            many = (change.old or "").count("\n") + 1
            self.absent |= {(*change.place[:-1], last[0] + i) for i in range(many)}
        if words := _words(change.place):
            for i in words:
                self.words[change.place[:-1]][i] |= {change.old, change.new}
        else:
            self.places[change.place] |= {change.old, change.new}

    def excuses(self, change: Change) -> bool:
        if words := _words(change.place):
            line = change.place[:-1]
            if line in self.absent and _same_kind(change.new, {change.old}):
                return True
            here = [self.words.get(line, {}).get(i) for i in words]
            if any(one is None for one in here):
                return False
            return _same_kind(change.new, set[str | None]().union(*(one for one in here if one)))  # fmt: skip
        last: Any = change.place[-1] if change.place else None
        if last == "spaces":
            # A longer number pushes the rest of its line along.
            return change.place[:-1] in self.words or change.place in self.places
        seen_there = self.places.get(change.place)
        return seen_there is not None and _same_kind(change.new, seen_there)

    def among(self, tree: Any) -> bool:
        """Whether most of it is something else each time."""
        if isinstance(tree, Blob):
            return bool(self.places)
        size = len(cast(list[Any], tree)) if isinstance(tree, (list, dict)) else 1
        those = {p[0] for p in (*self.words, *self.places) if p and isinstance(p[0], int)}  # fmt: skip
        return size > 4 and len(those) > size / 2


def _same_kind(new: str | None, seen: set[str | None]) -> bool:
    if new in seen:
        return True
    if new is None:
        return False
    said = [one for one in seen if one is not None]
    if "\n" in new or any("\n" in one for one in said):
        known = {template(line) for one in said for line in one.split("\n")}
        return all(template(line) in known for line in new.split("\n"))
    words = _WORD.findall(new)
    before = [_WORD.findall(one) for one in said]
    numbers = any(_kind(word) == "number" for one in before for word in one)
    # A place that holds one word, and each time another one, is a name that somebody has drawn.
    drawn = len(words) == 1 and sum(len(one) == 1 and _kind(one[0]) == "word" for one in before) > 1  # fmt: skip
    every = {word for one in before for word in one}
    return bool(words) and all(
        word in every
        or (numbers and _kind(word) == "number")
        or (drawn and _kind(word) == "word")
        for word in words
    )


# --- whole folders ---------------------------------------------------------------------------------------------------


def compare(
    old: Sequence[Files], new: Sequence[Files], plain: Sequence[Plain]
) -> Compared:
    """`plain` has one for each of the old runs, then one for each of the new ones. A difference has to be there in every new run."""
    clean, cleaned = plain[: len(old)], plain[len(old) :]
    steady, drawn = _names([{c(name) for name in one} for one, c in zip(old, clean, strict=True)])  # fmt: skip
    olds = [_by_name(one, c, steady, drawn) for one, c in zip(old, clean, strict=True)]
    news = [_by_name(one, c, steady, drawn) for one, c in zip(new, cleaned, strict=True)]  # fmt: skip
    # For each new run, what is different at which place.
    ways: list[dict[tuple[str, Place], list[Difference]]] = [{} for _ in new]
    ids: list[Difference] = []
    unread: set[str] = set()
    restless: set[str] = set()
    known = {name for one in olds for name in one}
    for name in sorted(known):
        trees = [read(one[name], name, c) for one, c in zip(olds, clean, strict=True) if name in one]  # fmt: skip
        first, noise = trees[0], _Noise()
        loose = Known(frozenset(_loose(trees)))
        for tree in trees[1:]:
            for change in changes(first, tree, loose):
                noise.add(change)
        loose = loose._replace(vary=noise.vary(first))
        if len(trees) < len(old) or noise.among(first):
            restless.add(name)
        for way, one, c in zip(ways, news, cleaned, strict=True):
            if name not in one:
                if len(trees) == len(old):
                    way[name, ()] = [Difference(name, "", _cut(_said(first)), GONE)]
                continue
            tree = read(one[name], name, c)
            for change in changes(first, tree, loose):
                if noise.excuses(change):
                    continue
                if _only_an_id(change):
                    ids.append(_shown(name, change, text=isinstance(first, Lines)))
                else:
                    said = _shown(name, change, text=isinstance(first, Lines))
                    way.setdefault((name, change.place), []).append(said)
            if (name, ()) in way and isinstance(tree, Blob):
                unread.add(f"{name}: {tree.why}")
    for way, one, c in zip(ways, news, cleaned, strict=True):
        for name in sorted(one.keys() - known):
            said = _cut(_said(read(one[name], name, c)))
            way[name, ()] = [Difference(name, "", GONE, said)]
    always = set(ways[0]).intersection(*ways[1:])
    return Compared(
        _together(x for at, those in ways[0].items() if at in always for x in those),
        ids=[*dict.fromkeys(ids)],
        once=_together(
            x
            for way in ways
            for at, those in way.items()
            if at not in always
            for x in those
        ),  # fmt: skip
        unread=sorted(unread),
        restless=sorted(restless),
        files=len(known),
    )


def _only_an_id(change: Change) -> bool:
    old, new = change.old or "", change.new or ""
    return bool(len(old) == len(new) and _ID.fullmatch(old) and _ID.fullmatch(new))


def _names(runs: Sequence[set[str]]) -> tuple[set[str], set[str]]:
    """The names that every run has, and what stays of the others, whose numbers are drawn anew each time."""
    steady = set[str].intersection(*runs)
    return steady, {template(name) for one in runs for name in one - steady}


def _by_name(files: Files, plain: Plain, steady: set[str], drawn: set[str]) -> dict[str, bytes | Blob]:  # fmt: skip
    out: dict[str, bytes | Blob] = {}
    for file, data in sorted(files.items()):
        name = plain(file)
        if name not in steady and (like := template(name)) in drawn:
            name, many = like, 1
            while name in out:
                many += 1
                name = f"{like} ({many})"
        out[name] = data
    return out


def _cut(text: str, to: int = CUT) -> str:
    text = " / ".join(line.strip() for line in text.split("\n") if line.strip()) or EMPTY  # fmt: skip
    return text if len(text) <= to else text[: to - 1] + "…"


def _shown(file: str, change: Change, *, text: bool) -> Difference:
    where = ""
    for step in change.place:
        if isinstance(step, tuple):
            break
        if isinstance(step, int) and text:
            break
        where += "[*]" if isinstance(step, int) else f".{step}" if step != "spaces" else ""  # fmt: skip
    old, new = change.old, change.new
    if change.around != ("", ""):
        old, new = change.around
        if (old and new) and old == new:
            old, new = change.old or "", change.new or ""
    if change.place and change.place[-1] == "spaces":
        old, new = f"{old} ", f"{new} (only the spaces are others)"
    return Difference(
        file,
        where.lstrip("."),
        None if old is None else _cut(old),
        None if new is None else _cut(new),
    )


def _together(those: Iterable[Difference]) -> list[Difference]:
    """The same thing at many places is one difference, and so is what has only got another place."""
    every = list(those)
    gone = {(one.file, one.old) for one in every if one.new is None}
    came = {(one.file, one.new) for one in every if one.old is None}
    moved = gone & came
    kinds: dict[tuple[str, str, str, str], Difference] = {}
    for one in every:
        if one.old is None and (one.file, one.new) in moved:
            continue
        if one.new is None and (one.file, one.old) in moved:
            one = one._replace(new=MOVED)
        # A line of a text is known by what it says, a field by its name and by the kind of its change.
        key = (one.file, one.where, template(one.old or "\0"), template(one.new or "\0"))  # fmt: skip
        had = kinds.get(key)
        kinds[key] = had._replace(times=had.times + 1) if had else one
    return list(kinds.values())
