import filecmp
import json
import math
import re
import struct
import zlib
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import groupby
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core.ways_read import Blob, Lines, Num, Plain, read

type Place = tuple[Any, ...]
type Files = Mapping[str, bytes | Blob]

GONE: Final = None
CUT: Final = 160
EMPTY: Final = "(an empty line)"
_PAIRED: Final = 6_000
_LOOKED: Final = 250_000
_ALIKE: Final = 0.45

_WORD: Final = re.compile(r"\w+(?:[.:+/@%#~\\-]+\w+|,\d+)*(?:-+|={1,2}(?!\S))?|[^\w\s]")
_WITH_DIGIT: Final = re.compile(r"[\w-]*\d[\w-]*")
_HEX: Final = re.compile(r"[0-9a-fA-F]{7,}")
_LETTER: Final = re.compile(r"(?!(?<=\d)e[-+]?\d)[^\W\d_]", re.I)
_NUMBER: Final = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


class Change(NamedTuple):
    place: Place
    old: str | None
    new: str | None
    around: tuple[str, str] = ("", "")
    line: tuple[str, str] | None = None
    instead: bool = False


MOVED: Final = "stands somewhere else"


class Difference(NamedTuple):
    file: str
    where: str
    old: str | None
    new: str | None
    times: int = 1

    @property
    def kind(self) -> tuple[str, str, str, str]:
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
    once: list[Difference] = field(default_factory=list[Difference])
    unread: list[str] = field(default_factory=list[str])
    restless: list[str] = field(default_factory=list[str])
    files: int = 0


def template(text: str) -> str:
    return _WITH_DIGIT.sub("0", text)


type Stretch = tuple[int, int, int, int]


def _stretches(a: Sequence[str], b: Sequence[str]) -> Iterator[Stretch]:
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


def _rows(path: Path) -> list[str]:
    rows: list[str] = []
    stream, rest = zlib.decompressobj(), b""
    with path.open("rb") as f:
        if f.read(16) != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
            raise ValueError
        width, height, depth, colour, _, _, interlace = struct.unpack(
            ">IIBBBBB", f.read(13)
        )
        if depth != 8 or colour not in (2, 6) or interlace or not width or not height:
            raise ValueError
        step = 1 + width * (3 if colour == 2 else 4)
        f.read(4)
        while True:
            size, kind = struct.unpack(">I4s", f.read(8))
            part = f.read(size)
            if int.from_bytes(f.read(4)) != zlib.crc32(part, zlib.crc32(kind)):
                raise ValueError
            if kind == b"IEND":
                break
            if kind == b"IDAT":
                block = rest + stream.decompress(part)
                end = len(block) // step * step
                rows.extend(str(hash(block[i : i + step])) for i in range(0, end, step))
                rest = block[end:]
    if not stream.eof or rest or len(rows) != height:
        raise ValueError
    return rows


def picture(old: Path, repeat: Path, new: Path) -> dict[str, Any]:
    if filecmp.cmp(old, new, shallow=False):
        return {}
    before, now = _rows(old), _rows(new)
    noise: set[tuple[int, int]] = set()
    if not filecmp.cmp(old, repeat, shallow=False):
        other = _rows(repeat)
        if len(before) == len(other) == len(now):
            for i, (a, b) in enumerate(zip(before, other, strict=True)):
                if a != b:
                    now[i : i + 2] = before[i : i + 2]
        else:
            noise = {(i, j) for i, j, _, _ in _stretches(before, other)}
    diff = [
        (i, j, k, m) for i, j, k, m in _stretches(before, now) if (i, j) not in noise
    ]
    if not diff:
        return {}
    sizes = [max(j - i, m - k) for i, j, k, m in diff]
    i, j, k, m = diff[sizes.index(max(sizes))]
    return dict(before_rows=[i, j], now_rows=[k, m], score=sum(sizes), rows=diff)


def _alike(a: Counter[str], b: Counter[str]) -> float:
    every = a.total() + b.total()
    return 2 * (a & b).total() / every if every else 1.0


def _telling(key: str) -> Counter[str]:
    with suppress(ValueError, RecursionError):
        if key[:1] == "{" and isinstance(one := json.loads(key), dict):
            values = json.dumps([*cast(dict[str, Any], one).values()], ensure_ascii=False)  # fmt: skip
            return Counter(x for x in _WORD.findall(template(values)) if _kind(x) != "mark")  # fmt: skip
    return Counter(_WORD.findall(template(key)))


def _pairs(
    a: Sequence[str], b: Sequence[str]
) -> Iterator[tuple[int | None, int | None]]:
    if len(a) * len(b) > _PAIRED or not a or not b:
        both = min(len(a), len(b))
        yield from ((x, x) for x in range(both))
        yield from ((x, None) for x in range(both, len(a)))
        yield from ((None, y) for y in range(both, len(b)))
        return
    words = [[_telling(one) for one in side] for side in (a, b)]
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


def _said(value: Any) -> str:
    if isinstance(value, Lines):
        return "\n".join(value)
    if isinstance(value, Blob):
        return value.why
    if isinstance(value, str):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


class Known(NamedTuple):
    loose: frozenset[Place] = frozenset()
    vary: Mapping[Place, Mapping[str, set[Any]]] = {}


def changes(a: Any, b: Any, loose: Known, at: Place = ()) -> Iterator[Change]:
    if type(a) is str and type(b) is str:
        if "\n" in a or "\n" in b:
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
    gone: list[tuple[int, str]] = []
    came: list[str] = []
    since = before

    def said(one: Any) -> str:
        return _said(one) if text else _said(one).replace("\n", " / ")

    def flush() -> Iterator[Change]:
        for those in [gone] if text and gone else [[one] for one in gone]:
            lost = "\n".join(one for _, one in those)
            yield Change((*at, (those[0][0], "gone")), lost, GONE, instead=bool(came))
        if came:
            yield Change((*at, (since, "new" if text else "member")), GONE, "\n".join(came))  # fmt: skip
        gone.clear()
        came.clear()

    for x, y in _pairs(_keys([one for _, one in old]), _keys(new)):
        if x is not None and y is not None:
            yield from flush()
            yield from changes(old[x][1], new[y], loose, (*at, old[x][0]))
            since = old[x][0] + 1
        elif x is not None:
            if not gone and not came:
                since = old[x][0]
            gone.append((old[x][0], said(old[x][1])))
        elif y is not None:
            came.append(said(new[y]))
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


def _loose(trees: Sequence[Any], at: Place = ()) -> Iterator[Place]:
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
    return cast(Place, place[-1]) if place and isinstance(place[-1], tuple) else ()


def _words(place: Place) -> range | None:
    last = _tail(place)
    if last[:1] != ("w",):
        return None
    return range(int(last[1]), max(int(last[-1]), int(last[1]) + 1))


type _Points = frozenset[tuple[Any, str]]
CHANCE: Final[_Points] = frozenset()


class _Noise:
    def __init__(self, runs: int) -> None:
        self.others = runs - 1
        self.places: set[Place] = set()
        self.words: dict[Place, dict[int, set[str | None]]] = defaultdict(lambda: defaultdict(set))  # fmt: skip
        self.texts: dict[Place, list[list[str]]] = defaultdict(list)
        self.lost: set[Place] = set()
        self.swapped: set[Place] = set()
        self.without: Counter[Place] = Counter()

    def vary(self, tree: Any) -> dict[Place, dict[str, set[Any]]]:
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
        place, tail = change.place, _tail(change.place)
        self.places.add(place)
        if words := _words(place):
            for i in words:
                self.words[place[:-1]][i] |= {change.old, change.new}
        elif tail[1:] == ("gone",):
            many = (change.old or "").count("\n") + 1
            lines = [(*place[:-1], tail[0] + i) for i in range(many)]
            (self.swapped if change.instead else self.lost).update(lines)
            self.without.update(lines)
        else:
            if change.new is None:
                self.lost.add(place)
            self.without[place] += 1
            self.texts[place] += [x.split("\n") for x in (change.old, change.new) if x is not None]  # fmt: skip

    def left(self, change: Change) -> Iterator[tuple[Change, _Points | None]]:
        place, tail = change.place, _tail(change.place)
        here, new = place[:-1], change.new
        points: _Points | None = None
        if tail[1:] == ("gone",):
            lines = (change.old or "").split("\n")

            def seen(i: int) -> bool:
                line = (*here, tail[0] + i)
                return line in self.lost or (change.instead and line in self.swapped)

            for seen_to_go, those in groupby(range(len(lines)), seen):  # fmt: skip
                if not seen_to_go:
                    i, *more = those
                    text = "\n".join(lines[i : i + 1 + len(more)])
                    yield change._replace(place=(*here, (tail[0] + i, "gone")), old=text), None  # fmt: skip
            return
        if tail[1:] in (("new",), ("member",)):
            yield from self._came(change, one_by_one=tail[1] == "member")
            return
        if _words(place):
            points = _word_by_word([change], self.words.get(here, {}), once=self._once(place))  # fmt: skip
        elif place[-1:] == ("spaces",):
            points = CHANCE if here in self.words or place in self.places else None
        elif new is None:
            points = CHANCE if place in self.lost else None
        elif texts := self.texts.get(place):
            each = [points for _, points in _line_by_line(new.split("\n"), texts)]
            points = None if None in each else CHANCE.union(*(x for x in each if x))
        if points != CHANCE:
            yield change, points

    def _once(self, place: Place) -> bool:
        return self.others > 0 and any(self.without[place[:n]] == self.others for n in range(1, len(place)))  # fmt: skip

    def _came(self, change: Change, *, one_by_one: bool) -> Iterator[tuple[Change, _Points | None]]:  # fmt: skip
        sure: list[str] = []
        for line, points in _line_by_line((change.new or "").split("\n"), self.texts.get(change.place, [])):  # fmt: skip
            if points is None and not one_by_one:
                sure.append(line)
            elif points != CHANCE:
                yield change._replace(new=line), points
        if sure:
            yield change._replace(new="\n".join(sure)), None

    def among(self, tree: Any) -> bool:
        if isinstance(tree, Blob):
            return bool(self.places)
        size = len(cast(list[Any], tree)) if isinstance(tree, (list, dict)) else 1
        those = {p[0] for p in self.places if p and isinstance(p[0], int)}
        return size > 4 and len(those) > size / 2


def _line_by_line(new: Sequence[str], runs: Sequence[Sequence[str]]) -> Iterator[tuple[str, _Points | None]]:  # fmt: skip
    kinds: list[dict[str, list[str]]] = []
    for run in runs:
        kinds.append(defaultdict(list))
        for line in run:
            kinds[-1][template(line)].append(line)
    many: Counter[str] = Counter()
    every: dict[str, dict[str, None]] = {}
    for i, line in enumerate(new):
        kind = template(line)
        at, there = many[kind], [run[kind] for run in kinds if kind in run]
        many[kind] += 1
        said = [those[at] for those in there if at < len(those)]
        if there and not said:
            if kind not in every:
                every[kind] = dict.fromkeys(x for those in there for x in those)
            said = [line if line in every[kind] else next(iter(every[kind]))]
        elif not there and all(len(run) == len(new) for run in runs):
            said = [run[i] for run in runs]
        points = _as_said(line, said) if said else None
        yield line, points and frozenset(((kind, at, where), word) for where, word in points)  # fmt: skip


def _as_said(new: str, said: Iterable[str]) -> _Points | None:
    first, *others = dict.fromkeys(said)
    seen: dict[int, set[str | None]] = defaultdict(set)
    for change in (change for other in others for change in _in_line(first, other, ())):
        for i in _words(change.place) or ():
            seen[i] |= {change.old, change.new}
    return _word_by_word(_in_line(first, new, ()), seen, once=not others)


def _word_by_word(those: Iterable[Change], seen: Mapping[int, set[str | None]], *, once: bool) -> _Points | None:  # fmt: skip
    out: set[tuple[Any, str]] = set()
    for change in those:
        if not (words := _words(change.place)):
            out |= {("spaces", change.new or "")} if once else set()
            continue
        here = [seen[i] for i in words if i in seen]
        if len(here) < len(words):
            if not once:
                return None
            here = [{change.old}]
        if (fresh := _could_say(change, here)) is None:
            return None
        out |= {(words.start, word) for word in fresh}
    return frozenset(out)


def _could_say(change: Change, here: Sequence[Collection[str | None]]) -> Collection[str] | None:  # fmt: skip
    old, new, seen = change.old, change.new, {x for one in here for x in one}
    if new in seen:
        return ()
    if new is None or (old is None and None not in seen):
        return None
    words = _WORD.findall(new)
    texts = [[_WORD.findall(x) for x in one if x is not None] for one in here]
    if None not in seen and len(words) > sum(max(map(len, one)) for one in texts):
        return None
    every = {word for one in texts for text in one for word in text}
    if not (fresh := [word for word in words if word not in every]):
        return [new]
    if all(_kind(word) == "number" for word in fresh):
        numbers = [word for word in every if _kind(word) == "number"]
        if not numbers or (any(map(_LETTER.search, fresh)) and not any(map(_LETTER.search, numbers))):  # fmt: skip
            return None
        times = (sum(any(_kind(word) == "number" for word in text) for text in one) for one in texts)  # fmt: skip
        return () if max(times) > 1 else fresh
    drawn = len(words) == len(here) == 1 and sum(len(x) == 1 and _kind(x[0]) == "word" for x in texts[0]) > 1  # fmt: skip
    return fresh if drawn else None


def compare(
    old: Sequence[Files], new: Sequence[Files], plain: Sequence[Plain]
) -> Compared:
    clean, cleaned = plain[: len(old)], plain[len(old) :]
    steady, drawn = _names([{c(name) for name in one} for one, c in zip(old, clean, strict=True)])  # fmt: skip
    olds = [_by_name(_plainly(one, c), steady, drawn) for one, c in zip(old, clean, strict=True)]  # fmt: skip
    news = [_by_name(_plainly(one, c), steady, drawn) for one, c in zip(new, cleaned, strict=True)]  # fmt: skip
    ways: list[list[_Found]] = [[] for _ in new]
    unsure: list[list[tuple[_Found, _Points]]] = [[] for _ in new]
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
                for left, points in noise.left(change):
                    said = _shown(name, left, text=isinstance(first, Lines))
                    found = _found(name, left, said, moves)
                    if points is None:
                        way.append(found)
                        if isinstance(tree, Blob):
                            unread.add(f"{name}: {tree.why}")
                    else:
                        at = name, change.place
                        maybe.append((found, frozenset(((at, where), word) for where, word in points)))  # fmt: skip
    open_ = [{point for _, points in maybe for point in points} for maybe in unsure]
    where = [{at for at, _ in points} for points in open_]
    for way, maybe in zip(ways, unsure, strict=True):
        for found, points in maybe:
            if any(all(one in its or one[0] not in at for its, at in zip(open_, where, strict=True)) for one in points):  # fmt: skip
                way.append(found)
    for way, one, c in zip(ways, news, cleaned, strict=True):
        for name in sorted(one.keys() - known):
            said = _cut(_said(read(one[name], name, c)))
            way.append(_found(name, Change((), GONE, ""), Difference(name, "", GONE, said), set()))  # fmt: skip
    always, once = _twice(ways)
    return Compared(
        _together(always),
        once=_together(once),
        unread=sorted(unread),
        restless=sorted(restless),
        files=len(known),
    )


type _Text = tuple[int, str]


class _Found(NamedTuple):
    said: Difference
    parts: set[Any]
    offers: set[Any]
    asks: set[Any]


def _texts(change: Change) -> set[_Text]:
    tail, sides = _tail(change.place), (change.old, change.new)
    if tail[:1] == ("w",) or change.place[-1:] == ("spaces",):
        inside = len(change.place) > 1 and isinstance(change.place[-2], int)
        sides = change.line if change.line and inside else ()
    elif not tail:
        sides = ()
    return {(new, line) for new, side in enumerate(sides) for line in (side or "").split("\n") if line.strip()}  # fmt: skip


def _found(name: str, change: Change, said: Difference, moves: set[_Text]) -> _Found:
    place, tail, texts = change.place, _tail(change.place), _texts(change) - moves
    parts: set[Any]
    offers: set[Any] = set()
    if tail[1:] == ("gone",):
        spots = [(name, (*place[:-1], tail[0] + i)) for i in range((change.old or "").count("\n") + 1)]  # fmt: skip
        parts = offers = {("gone", spot) for spot in spots}
        asks = {(form, spot) for form in ("gone", "at", "in") for spot in spots}
        form, others = "line", ("line", "word")
    elif tail and not _words(place):
        spot: Any = name, (*place[:-1], tail[0])
        parts = {(spot, template(x)) for x in (change.new or "").split("\n")}
        offers, asks = {("new", spot)}, {("new", spot), ("at", spot)}
        form, others = "line", ("line", "word")
    else:
        kind, words = name, _words(place)
        if words or place[-1:] == ("spaces",):
            place = place[:-1]
        elif change.old is GONE:
            kind = name if place else template(name)
            place = (*place[:-1], *(template(str(x)) for x in place[-1:]))
        spot = kind, place
        parts = {(spot, i) for i in words or (-1,)}
        around = [(name, place[:n]) for n in range(1, len(place) + 1)]
        offers = {("at", spot), *(("in", x) for x in around)}
        asks = {("at", spot), ("new", spot), *(("gone", x) for x in around)}
        if change.new is None:
            offers.add(("gone", spot))
            asks.add(("in", spot))
        if change.line:
            offers.add(changed := ("changed", name, change.line))
            asks.add(changed)
        form, others = "word", ("line",)
    return _Found(
        said,
        parts,
        offers | {(form, name, x) for x in texts},
        asks | {(other, name, x) for other in others for x in texts},
    )


def _twice(ways: Sequence[Sequence[_Found]]) -> tuple[list[Difference], list[Difference]]:  # fmt: skip
    parts = _in_all([{part for one in way for part in one.parts} for way in ways])
    offers = [{x for one in way if not one.parts & parts for x in one.offers} for way in ways]  # fmt: skip
    twice: list[Difference] = []
    once: list[Difference] = []
    for run, way in enumerate(ways):
        others = [its for i, its in enumerate(offers) if i != run]
        for one in way:
            if not one.parts & parts and not all(one.asks & its for its in others):
                once.append(one.said)
            elif run == 0:
                twice.append(one.said)
    return twice, once


def _in_all[T](runs: Iterable[set[T]]) -> set[T]:
    return set[T].intersection(*runs)


def _names(runs: Sequence[set[str]]) -> tuple[set[str], set[str]]:
    many = Counter(name for one in runs for name in one)
    steady = {name for name, times in many.items() if times > 1 or len(runs) == 1}
    return steady, {template(name) for name in many.keys() - steady}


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


def _learn(trees: Sequence[Any], at: Place, keys: _Keys) -> None:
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
    far = [_far(one) for one in those]
    ends = [0]
    if len({step for step, *_ in far}) > 1:
        way = [one[1] for one in far]
        for i in (way.index(min(way)), way.index(max(way))):
            if all(far[i][2] != far[had][2] for had in ends):
                ends.append(i)
    first = those[0]._replace(times=len(those) - len(ends) + 1)
    return [first, *(those[i] for i in ends[1:])]


def _far(one: Difference) -> tuple[float, float, float]:

    def measure(x: float) -> float:
        return math.copysign(math.log1p(abs(x)), x)

    sides = ([float(x.replace(",", "")) for x in _NUMBER.findall(side or "")] for side in (one.old, one.new))  # fmt: skip
    steps = [
        (
            b - a,
            measure(b) - measure(a),
            (b - a) / max(abs(a), abs(b)) if a and b else b - a,
        )  # fmt: skip
        for a, b in zip(*sides, strict=False)
        if a != b
    ]
    step, way, part = max(steps, key=lambda x: abs(x[1]), default=(0, 0, 0))
    return round(step, 9), way, round(part, 9)
