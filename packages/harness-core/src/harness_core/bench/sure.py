from __future__ import annotations

import math
import random
from collections.abc import Callable, Iterable, Sequence
from itertools import combinations
from typing import Final, NamedTuple, Self

_Z: Final = 1.96
_DRAWS: Final = 2000
_EXACT: Final = 14
CHANCE: Final = 0.025


def share(part: int, whole: int) -> tuple[float, float]:
    if not whole:
        return 0.0, 1.0
    p, z = part / whole, _Z * _Z / whole
    middle = (p + z / 2) / (1 + z)
    wide = _Z * math.sqrt(p * (1 - p) / whole + z / whole / 4) / (1 + z)
    return max(0.0, middle - wide), min(1.0, middle + wide)


def drawn[T](cases: Sequence[T], value: Callable[[Sequence[T]], float | None]) -> tuple[float, float] | None:  # fmt: skip
    if len(cases) < 2:
        return None
    dice, found = random.Random(len(cases)), list[float]()
    for _ in range(_DRAWS):
        if (one := value(dice.choices(cases, k=len(cases)))) is not None:
            found.append(one)
    if len(found) < _DRAWS / 2:
        return None
    found.sort()
    return found[int(len(found) * 0.025)], found[int(len(found) * 0.975)]


def shuffled[T](before: Sequence[T], now: Sequence[T], value: Callable[[Sequence[T]], float | None]) -> float | None:  # fmt: skip
    old, new = value(before), value(now)
    if old is None or new is None:
        return None
    all_, places = [*before, *now], range(len(before) + len(now))
    seen, as_far, many = (new - old) * (1 - 1e-9), 0, 0
    for chosen in combinations(places, len(now)):
        one = value([all_[n] for n in chosen])
        other = value([all_[n] for n in places if n not in chosen])
        if one is not None and other is not None:
            many += 1
            as_far += one - other >= seen if seen > 0 else one - other <= seen
    return (as_far if seen > 0 else -as_far) / many


def signs(gains: Sequence[float]) -> float:
    sizes, whole = [abs(one) for one in gains if one], sum(gains)
    if not sizes or not whole:
        return 1.0
    as_far, seen = 0, abs(whole) * (1 - 1e-9)
    if len(sizes) <= _EXACT:
        sums = [0.0]
        for size in sizes:
            sums = [one + step for one in sums for step in (size, -size)]
        as_far, many = sum(one >= seen for one in sums), len(sums)
    else:
        dice, many = random.Random(len(sizes)), 5 * _DRAWS
        as_far = sum(sum(size if dice.random() < 0.5 else -size for size in sizes) >= seen for _ in range(many))  # fmt: skip
        as_far += 1
        many += 1
    return as_far / many if whole > 0 else -as_far / many


def swapped[T](one: Sequence[T], other: Sequence[T], value: Callable[[Sequence[T]], float | None]) -> float | None:  # fmt: skip
    if len(one) + len(other) <= _EXACT:
        return shuffled(one, other, value)
    old, new = value(one), value(other)
    if old is None or new is None or old == new:
        return None
    all_, dice, as_far, many = [*one, *other], random.Random(len(one) * 1000 + len(other)), 1, 1  # fmt: skip
    for _ in range(_DRAWS):
        dice.shuffle(all_)
        a, b = value(all_[: len(one)]), value(all_[len(one) :])
        if a is not None and b is not None:
            many += 1
            as_far += b - a >= new - old if new > old else b - a <= new - old
    return as_far / many if new > old else -as_far / many


class Sums(NamedTuple):
    cases: int = 0
    many: int = 0
    many2: int = 0
    got: int = 0
    got2: int = 0
    both: int = 0

    @classmethod
    def of(cls, cases: Iterable[tuple[int, int]]) -> Self:
        rows = [(n, got) for n, got in cases if n]
        return cls(len(rows), sum(n for n, _ in rows), sum(n * n for n, _ in rows), sum(got for _, got in rows), sum(got * got for _, got in rows), sum(n * got for n, got in rows))  # fmt: skip

    def plus(self, other: Sums) -> Sums:
        return Sums(*(a + b for a, b in zip(self, other, strict=True)))

    @property
    def rate(self) -> float:
        return self.got / self.many if self.many else 0.0

    @property
    def wide(self) -> float:
        if self.cases < 2:
            return math.inf
        rate = self.rate
        off = self.got2 - 2 * rate * self.both + rate * rate * self.many2
        return self.cases / (self.cases - 1) * max(off, 0.0) / self.many**2


def always(one: Sums, other: Sums, matters: float) -> tuple[float, float]:
    wide, mix = one.wide + other.wide, matters * matters
    if not math.isfinite(wide) or not mix:
        return -math.inf, math.inf
    wide = max(wide, 1e-12)
    half = math.sqrt(2 * wide * (wide + mix) / mix * (math.log(20) + math.log((wide + mix) / wide) / 2))  # fmt: skip
    middle = other.rate - one.rate
    return middle - half, middle + half
