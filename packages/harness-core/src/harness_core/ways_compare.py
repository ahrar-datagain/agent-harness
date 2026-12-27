"""What is different between what two versions of a program have put out, without anybody having said what is right.

The old version has gone the same way twice or more. Where its own runs differ, the place is noise: this field, this word in this
line, never the whole file. At such a place anything of the same kind passes, but an empty answer instead of a number does not.
Only what was seen to differ is noise, and nothing because of how it looks. What the old version has shown only once is noise if the
runs of the new one don't agree on it either. Every place is counted in the first run of the old version, so a line that is new above
it moves nothing.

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
_AMOUNT: Final = re.compile(r"\d+(?:e\d+)?", re.I)
"""A number alone looks like an id too, and can be an amount, a date or a count."""
_IDS: Final = re.compile(rf"\b(?:{_ID.pattern})\b", re.I)
_NUMBER: Final = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


class Change(NamedTuple):
    place: Place
    old: str | None
    new: str | None
    # A piece of what stands around it, for whoever reads it.
    around: tuple[str, str] = ("", "")
    # The whole line, if it is about a part of one.
    line: tuple[str, str] | None = None


MOVED: Final = "stands somewhere else"


class Difference(NamedTuple):
    """One thing that is different, however often it occurs."""

    file: str
    # In words, such as `rows[*].total`. Empty for a line of a text.
    where: str
    old: str | None
    new: str | None
    times: int = 1

    @property
    def kind(self) -> tuple[str, str, str, str]:
        """What it is without its numbers: a line of a text by what it says, a field by its name and by the kind of its change."""
        return self.file, self.where, template(self.old or "\0"), template(self.new or "\0")  # fmt: skip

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
        yield Change((*at, "spaces"), a, b, (_around(a, 0, 0), _around(b, 0, 0)), (a, b))  # fmt: skip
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
            (a, b),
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


def _tail(place: Place) -> Place:
    """What a place ends with inside of a text: which words, or which lines."""
    return cast(Place, place[-1]) if place and isinstance(place[-1], tuple) else ()


def _words(place: Place) -> range | None:
    """Which words of a line this place is about, if it is about words."""
    last = _tail(place)
    if last[:1] != ("w",):
        return None
    return range(int(last[1]), max(int(last[-1]), int(last[1]) + 1))


class _Noise:
    """The places at which the old version differs from itself, and what it said there."""

    def __init__(self, runs: int) -> None:
        self.runs = runs
        self.words: dict[Place, dict[int, set[str | None]]] = defaultdict(lambda: defaultdict(set))  # fmt: skip
        self.places: dict[Place, list[str | None]] = defaultdict(list)
        # What the first run has and so many of the others don't.
        self.absent: Counter[Place] = Counter()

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
        last = _tail(change.place)
        if last[-1:] == ("gone",):
            many = (change.old or "").count("\n") + 1
            self.absent.update((*change.place[:-1], last[0] + i) for i in range(many))
        elif change.new is GONE and not last:
            self.absent[change.place] += 1
        if words := _words(change.place):
            for i in words:
                self.words[change.place[:-1]][i] |= {change.old, change.new}
        else:
            self.places[change.place] += [change.old, change.new]

    def excuses(self, change: Change) -> bool | None:
        """Whether the old version could have said this too. None if it has said something there only once, so that nobody knows."""
        if words := _words(change.place):
            line = change.place[:-1]
            here = [self.words.get(line, {}).get(i) for i in words]
            if all(here):
                return _could_say(change.new, [x for one in here if one for x in one])
            return self._once(change)
        last: Any = change.place[-1] if change.place else None
        if last == "spaces":
            # A longer number pushes the rest of its line along.
            return change.place[:-1] in self.words or change.place in self.places
        if seen_there := self.places.get(change.place):
            return _could_say(change.new, seen_there)
        return self._once(change)

    def _once(self, change: Change) -> bool | None:
        """Something is different in what only the first of the old runs had. Nobody has seen yet what of it is another one each time."""
        place, others = change.place, self.runs - 1
        if others and any(self.absent[place[:n]] == others for n in range(1, len(place) + 1)):  # fmt: skip
            return False if _could_say(change.new, [change.old]) is False else None
        return False

    def among(self, tree: Any) -> bool:
        """Whether most of it is something else each time."""
        if isinstance(tree, Blob):
            return bool(self.places)
        size = len(cast(list[Any], tree)) if isinstance(tree, (list, dict)) else 1
        those = {p[0] for p in (*self.words, *self.places) if p and isinstance(p[0], int)}  # fmt: skip
        return size > 4 and len(those) > size / 2


def _could_say(new: str | None, seen: Sequence[str | None]) -> bool | None:
    """Whether this differs from what the old version has said only where that differs from itself. None if it has said it only once."""
    if new in seen:
        return True
    if new is None:
        return False
    said = [one for one in seen if one is not None]
    if "\n" in new or any("\n" in one for one in said):
        known: dict[str, list[str]] = defaultdict(list)
        for line in (line for one in said for line in one.split("\n")):
            known[template(line)].append(line)
        lines = [_could_say(line, known.get(template(line), [])) for line in new.split("\n")]  # fmt: skip
        return False if False in lines else None if None in lines else True
    words = _WORD.findall(new)
    before = [_WORD.findall(one) for one in said]
    shape = [template(word) for word in words]
    if same := [one for one in before if [template(word) for word in one] == shape]:
        # The same but for its numbers. Each that is a new one has to be one that was another one before.
        fresh = [{one[i] for one in same} for i, word in enumerate(words) if all(one[i] != word for one in same)]  # fmt: skip
        if fresh and len(same) == 1:
            return None
        return all(len(those) > 1 for those in fresh)
    numbers = any(_kind(word) == "number" for one in before for word in one)
    # A place that holds one word, and each time another one, is a name that somebody has drawn.
    drawn = len(words) == 1 and sum(len(one) == 1 and _kind(one[0]) == "word" for one in before) > 1  # fmt: skip
    every = {word for one in before for word in one}
    alike = bool(words) and all(
        word in every
        or (numbers and _kind(word) == "number")
        or (drawn and _kind(word) == "word")
        for word in words
    )
    return None if alike and len(said) == 1 else alike


# --- whole folders ---------------------------------------------------------------------------------------------------


def compare(
    old: Sequence[Files], new: Sequence[Files], plain: Sequence[Plain]
) -> Compared:
    """`plain` has one for each of the old runs, then one for each of the new ones. A difference has to be there in every new run."""
    clean, cleaned = plain[: len(old)], plain[len(old) :]
    steady, drawn = _names([{c(name) for name in one} for one, c in zip(old, clean, strict=True)])  # fmt: skip
    olds = [_by_name(_plainly(one, c), steady, drawn) for one, c in zip(old, clean, strict=True)]  # fmt: skip
    news = [_by_name(_plainly(one, c), steady, drawn) for one, c in zip(new, cleaned, strict=True)]  # fmt: skip
    # For each new run, what is different.
    ways: list[list[_Found]] = [[] for _ in new]
    # The same for what the old version has shown only once, with what is there now.
    unsure: list[dict[tuple[str, Place], tuple[Change, _Found]]] = [{} for _ in new]
    ids: list[Difference] = []
    had: set[str] | None = None
    unread: set[str] = set()
    restless: set[str] = set()
    known = {name for one in olds for name in one}
    for name in sorted(known):
        trees = [read(one[name], name, c) for one, c in zip(olds, clean, strict=True) if name in one]  # fmt: skip
        keys: _Keys = {}
        _learn(trees, (), keys)
        trees = [_renamed(tree, (), keys) for tree in trees]
        first, noise, moves = trees[0], _Noise(len(trees)), set[_Text]()
        loose = Known(frozenset(_loose(trees)))
        for tree in trees[1:]:
            for change in changes(first, tree, loose):
                noise.add(change)
                moves |= _texts(change)
        loose = loose._replace(vary=noise.vary(first))
        if len(trees) < len(old) or noise.among(first):
            restless.add(name)
        for way, maybe, one, c in zip(ways, unsure, news, cleaned, strict=True):
            if name not in one:
                if len(trees) == len(old):
                    way.append(_found(name, Change((), "", GONE), Difference(name, "", _cut(_said(first)), GONE), moves))  # fmt: skip
                continue
            tree = _renamed(read(one[name], name, c), (), keys)
            for change in changes(first, tree, loose):
                if excused := noise.excuses(change):
                    continue
                said = _shown(name, change, text=isinstance(first, Lines))
                if _only_an_id(change):
                    had = _ids(olds[0]) if had is None else had
                    if change.new not in had:
                        ids.append(said)
                        continue
                    # It isn't a new one: it points to something else that was there before.
                found = _found(name, change, said, moves)
                if excused is None:
                    maybe[name, change.place] = change, found
                else:
                    way.append(found)
            if isinstance(tree, Blob) and way and way[-1].place == (name, ()):
                unread.add(f"{name}: {tree.why}")
    for way, maybe in zip(ways, unsure, strict=True):
        for at, (_, found) in maybe.items():
            if len({one[at][0].new for one in unsure if at in one}) == 1:
                way.append(found)
    for way, one, c in zip(ways, news, cleaned, strict=True):
        for name in sorted(one.keys() - known):
            said = _cut(_said(read(one[name], name, c)))
            way.append(_found(name, Change((), GONE, ""), Difference(name, "", GONE, said), set()))  # fmt: skip
    always, once = _twice(ways)
    return Compared(
        _together(always),
        ids=[*dict.fromkeys(ids)],
        once=_together(once),
        unread=sorted(unread),
        restless=sorted(restless),
        files=len(known),
    )


type _Text = tuple[int, str]
"""A line, and whether it is one of the new version."""


class _Found(NamedTuple):
    """Something that one run of the new version shows and the old one doesn't, and by what another run is seen to show it too."""

    said: Difference
    place: tuple[str, Place]
    # The line and not the word, because that line can say something else each time. What only the new version has goes by the kind of
    # its name, because the name can be drawn.
    spot: tuple[str, Place]
    # What is gone and what is new, line by line. One run may see a line that has changed where another one sees it go and a new one come.
    texts: set[_Text]


def _texts(change: Change) -> set[_Text]:
    tail, sides = _tail(change.place), (change.old, change.new)
    if tail[:1] == ("w",) or change.place[-1:] == ("spaces",):
        inside = len(change.place) > 1 and isinstance(change.place[-2], int)
        sides = change.line if change.line and inside else ()
    elif not tail:
        sides = ()
    return {(new, line) for new, side in enumerate(sides) for line in (side or "").split("\n") if line.strip()}  # fmt: skip


def _found(name: str, change: Change, said: Difference, moves: set[_Text]) -> _Found:
    """`moves` is what comes and goes in the old version too, at one place or another. That it is there again says nothing."""
    kind, spot, tail = name, change.place, _tail(change.place)
    if tail[:1] == ("w",) or spot[-1:] == ("spaces",):
        spot = spot[:-1]
    elif tail:
        spot = (*spot[:-1], tail[0])
    elif change.old is GONE:
        if spot:
            spot = (*spot[:-1], template(str(spot[-1])))
        else:
            kind = template(name)
    return _Found(said, (name, change.place), (kind, spot), _texts(change) - moves)


def _in_all[T](runs: Iterable[set[T]]) -> set[T]:
    return set[T].intersection(*runs)


def _twice(ways: Sequence[Sequence[_Found]]) -> tuple[list[Difference], list[Difference]]:  # fmt: skip
    """What every run of the new version has shown, as the first one has said it, and what only some have."""
    places = _in_all([{one.place for one in way} for way in ways])
    spots = _in_all([{one.spot for one in way} for way in ways])
    texts = _in_all([{(one.place[0], *text) for one in way for text in one.texts} for way in ways])  # fmt: skip

    def again(one: _Found) -> bool:
        return any((one.place[0], *text) in texts for text in one.texts)

    # Where a line says the same in each run, what else is in it was chance.
    exact = {one.spot for one in ways[0] if one.place in places}
    always = [
        one.said
        for one in ways[0]
        if one.place in places
        or (one.spot in spots and one.spot not in exact)
        or again(one)
    ]
    once = [one.said for way in ways for one in way if one.spot not in spots and not again(one)]  # fmt: skip
    return always, once


def _only_an_id(change: Change) -> bool:
    old, new = change.old or "", change.new or ""
    if _AMOUNT.fullmatch(old) and _AMOUNT.fullmatch(new):
        return False
    return bool(len(old) == len(new) and _ID.fullmatch(old) and _ID.fullmatch(new))


def _ids(files: Mapping[str, bytes | Blob]) -> set[str]:
    texts = (one.decode(errors="replace") for one in files.values() if isinstance(one, bytes))  # fmt: skip
    return {found for text in texts for found in _IDS.findall(text)}


def _names(runs: Sequence[set[str]]) -> tuple[set[str], set[str]]:
    """The names that every run has, and what stays of the others, whose numbers are drawn anew each time."""
    steady = _in_all(runs)
    return steady, {template(name) for one in runs for name in one - steady}


def _plainly(files: Files, plain: Plain) -> Iterator[tuple[str, bytes | Blob]]:
    return ((plain(file), data) for file, data in sorted(files.items()))


def _by_name[T](those: Iterable[tuple[str, T]], steady: set[str], drawn: set[str]) -> dict[str, T]:  # fmt: skip
    out: dict[str, T] = {}
    many: Counter[str] = Counter()
    for name, data in those:
        if name not in steady and (like := template(name)) in drawn:
            name = ""
            while not name or name in out or name in steady:
                many[like] += 1
                name = like if many[like] == 1 else f"{like} ({many[like]})"
        out[name] = data
    return out


type _Keys = dict[Place, tuple[set[str], set[str]]]
"""For each dict of an answer the keys that every run has, and the kinds of those that are drawn. A list has None in the place."""


def _learn(trees: Sequence[Any], at: Place, keys: _Keys) -> None:
    """Keys can be drawn anew each time, just as the names of files. What stands under them is compared all the same."""
    todo: list[tuple[Place, list[list[Any]]]] = [(at, [[tree] for tree in trees])]
    while todo:
        at, runs = todo.pop()
        dicts = [those for run in runs if (those := [cast(dict[str, Any], x) for x in run if isinstance(x, dict)])]  # fmt: skip
        if len(dicts) > 1:
            steady, drawn = _names([{key for one in those for key in one} for those in dicts])  # fmt: skip
            if drawn:
                keys[at] = steady, drawn
            behind: dict[str, list[list[Any]]] = defaultdict(lambda: [[] for _ in dicts])  # fmt: skip
            for i, those in enumerate(dicts):
                for key, value in (pair for one in those for pair in one.items()):
                    if isinstance(value, (dict, list)) and not isinstance(value, Lines):
                        behind[key if key in steady else template(key)][i].append(value)
            todo += [((*at, key), inside) for key, inside in behind.items()]
        lists = [[cast(list[Any], x) for x in run if isinstance(x, list) and not isinstance(x, Lines)] for run in runs]  # fmt: skip
        members: list[list[Any]] = [[x for one in those for x in one if isinstance(x, (dict, list))] for those in lists]  # fmt: skip
        if sum(map(bool, members)) > 1:
            todo.append(((*at, None), members))


def _renamed(tree: Any, at: Place, keys: _Keys) -> Any:
    if not keys or isinstance(tree, Lines):
        return tree
    if isinstance(tree, list):
        return [_renamed(one, (*at, None), keys) for one in cast(list[Any], tree)]
    if not isinstance(tree, dict):
        return tree
    steady, drawn = keys.get(at, (set[str](), set[str]()))
    inside = (
        (key, _renamed(value, (*at, key if key in steady or template(key) not in drawn else template(key)), keys))
        for key, value in cast(dict[str, Any], tree).items()
    )  # fmt: skip
    return _by_name(inside, steady, drawn)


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
    kinds: dict[tuple[str, str, str, str], list[Difference]] = defaultdict(list)
    for one in every:
        if one.old is None and (one.file, one.new) in moved:
            continue
        if one.new is None and (one.file, one.old) in moved:
            one = one._replace(new=MOVED)
        kinds[one.kind].append(one)
    return [one for those in kinds.values() for one in _apart_from(those)]


def _apart_from(those: Sequence[Difference]) -> list[Difference]:
    """One for all of a kind, and by itself what went furthest up and furthest down: 100 to 105 says nothing of 200 to 999,999."""
    far = [_far(one) for one in those]
    ends = [0]
    if len({step for step, _ in far}) > 1:
        for i in (min(range(len(far)), key=lambda i: far[i][1]), max(range(len(far)), key=lambda i: far[i][1])):  # fmt: skip
            if all(far[i][1] != far[had][1] for had in ends):
                ends.append(i)
    first = those[0]._replace(times=len(those) - len(ends) + 1)
    return [first, *(those[i] for i in ends[1:])]


def _far(one: Difference) -> tuple[float, float]:
    """How far its numbers went: the step, and that as a part of the larger number, from -2 to 2."""
    sides = ([float(x.replace(",", "")) for x in _NUMBER.findall(side or "")] for side in (one.old, one.new))  # fmt: skip
    steps = [(round(b - a, 9), (b - a) / max(abs(a), abs(b))) for a, b in zip(*sides, strict=False) if a != b]  # fmt: skip
    return max(steps, key=lambda x: abs(x[1]), default=(0, 0))
