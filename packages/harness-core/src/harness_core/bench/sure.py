"""How sure a number is: the interval in which it lies in 95 of 100 cases, never a bare share."""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence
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
