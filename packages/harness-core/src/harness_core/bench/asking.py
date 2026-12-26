"""Many closed questions to a model, a few at a time. Several cases go into one question, because each question costs its own beginning."""

from __future__ import annotations

import tomllib
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core.ask import BROKEN, LATE, NO_NETWORK, Reply, ask
from harness_core.history_text import items_of

_USUAL: Final = tomllib.loads(Path(__file__).with_name("bench.toml").read_text())
JUDGE: Final[str] = _USUAL["judge"]
EFFORT: Final[str] = _USUAL["effort"]
AT_ONCE: Final = 6
LIMIT_S: Final = 180.0
_AGAIN: Final = (BROKEN, LATE, NO_NETWORK)


class Sorted(NamedTuple):
    said: dict[str, dict[str, Any]]
    """By the ID of the case. One that is missing got no answer, and comes again next time."""
    tokens: int
    why: str
    """The most frequent reason for a missing answer, if there is any."""


def twice(system: str, text: str, model: str, effort: str, limit_s: float) -> Reply:
    """Once more if the answer was late or broken. Both count in what it cost."""
    first = ask(system, text, model=model, effort=effort, limit_s=limit_s)
    if first.why not in _AGAIN:
        return first
    more = ask(system, text, model=model, effort=effort, limit_s=limit_s)
    return more._replace(
        tokens_in=first.tokens_in + more.tokens_in,
        tokens_out=first.tokens_out + more.tokens_out,
        seconds=first.seconds + more.seconds,
    )


def each[T](job: Callable[[T], Reply], cases: Sequence[T]) -> list[Reply]:
    with ThreadPoolExecutor(AT_ONCE) as pool:
        return [*pool.map(job, cases)]


def sort(system: str, cases: Sequence[tuple[str, str]], pack: int, model: str = JUDGE) -> Sorted:  # fmt: skip
    """Ask about each case, ``pack`` of them in one question. The answer has to name each case by its number, and one that it leaves out
    or names twice counts as not answered: nobody guesses which one was meant."""
    packs = [cases[n : n + pack] for n in range(0, len(cases), pack)]

    def one(some: Sequence[tuple[str, str]]) -> Reply:
        text = "\n\n".join(f"===== CASE {n} =====\n{said}" for n, (_, said) in enumerate(some, 1))  # fmt: skip
        return twice(system, text, model, EFFORT, LIMIT_S)

    found, tokens, whys = dict[str, dict[str, Any]](), 0, list[str]()
    for some, reply in zip(packs, each(one, packs), strict=True):
        tokens += reply.tokens_in + reply.tokens_out
        rows = items_of((reply.answer or {}).get("cases"))
        numbers = [row.get("n") for row in rows]
        if reply.why or not rows:
            whys.append(reply.why or BROKEN)
        for row, n in zip(rows, numbers, strict=True):
            if isinstance(n, int) and 1 <= n <= len(some) and numbers.count(n) == 1:
                found[some[n - 1][0]] = row
    return Sorted(found, tokens, max(whys, key=whys.count, default=""))
