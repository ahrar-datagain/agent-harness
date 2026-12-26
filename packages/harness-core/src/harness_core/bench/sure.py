"""How sure a number is: the interval in which it lies in 95 of 100 cases, never a bare share."""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence
from itertools import combinations
from typing import Final

_Z: Final = 1.96
_DRAWS: Final = 2000


def share(part: int, whole: int) -> tuple[float, float]:
    """Wilson's interval for a share. It also holds for few cases, and for none or all of them."""
    if not whole:
        return 0.0, 1.0
    p, z = part / whole, _Z * _Z / whole
    middle = (p + z / 2) / (1 + z)
    wide = _Z * math.sqrt(p * (1 - p) / whole + z / whole / 4) / (1 + z)
    return max(0.0, middle - wide), min(1.0, middle + wide)


def drawn[T](cases: Sequence[T], value: Callable[[Sequence[T]], float | None]) -> tuple[float, float] | None:  # fmt: skip
    """What ``value`` would have been with other cases of the same kind: they are drawn again and again out of these. Whatever belongs
    together has to be one case. Nothing if there are too few to say anything."""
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
    """How often would days in another order differ at least as much, in the same direction? Above zero if ``value`` has risen, below
    if it has fallen. From 0.025 on it can be chance. Nothing if there is nothing to compare.

    Drawing the cases again (``drawn``) said "better" or "worse" of 14 days in random order in 13 to 16 of 100 cases, because one week has
    so few of them. This is exact for any number: with fewer than four days on a side it is never sure."""
    old, new = value(before), value(now)
    if old is None or new is None:
        return None
    all_, places = [*before, *now], range(len(before) + len(now))
    # The days as they were are one of these orders too, whatever a sum of fractions makes of it.
    seen, as_far, many = (new - old) * (1 - 1e-9), 0, 0
    for chosen in combinations(places, len(now)):
        one = value([all_[n] for n in chosen])
        other = value([all_[n] for n in places if n not in chosen])
        if one is not None and other is not None:
            many += 1
            as_far += one - other >= seen if seen > 0 else one - other <= seen
    return (as_far if seen > 0 else -as_far) / many
