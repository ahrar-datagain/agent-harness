"""Aho-Corasick over bytes: every occurrence of every pattern in one left-to-right pass.

Built as a full DFA over a compact alphabet (only the bytes the patterns use, plus one class for every other byte):
each input byte costs one table lookup, so a scan is O(len(data) + matches) whatever the number of patterns. Build is
O(total pattern length × alphabet). Measured on an 18-core Linux host (CPython 3.15, one thread): about 1.0-1.5 s per
9 MB for 10 to 1,000 patterns.

Standard library only: pyahocorasick has no CPython 3.15 wheels, and ahocorasick-rs (which has them) would put a native
wheel in the security gate for a ~20x speed-up the gate does not need.
"""

from collections import deque
from collections.abc import Sequence
from typing import final


@final
class Automaton:
    """Finds every (end offset, pattern index) of ``patterns`` in a byte string. Patterns are non-empty."""

    __slots__ = ("_classes", "_out", "_table", "_width", "lengths")

    def __init__(self, patterns: Sequence[bytes]) -> None:
        """In the table each state holds where the row of the next one begins, so the search needs no multiplication."""
        self.lengths: tuple[int, ...] = tuple(len(p) for p in patterns)
        alphabet = sorted({b for p in patterns for b in p})
        index = {b: i + 1 for i, b in enumerate(alphabet)}
        width = len(alphabet) + 1
        self._width = width
        self._classes = bytes(index.get(b, 0) for b in range(256))

        goto: list[dict[int, int]] = [{}]
        out: list[list[int]] = [[]]
        for n, pattern in enumerate(patterns):
            state = 0
            for b in pattern:
                c = index[b]
                nxt = goto[state].get(c)
                if nxt is None:
                    nxt = len(goto)
                    goto.append({})
                    out.append([])
                    goto[state][c] = nxt
                state = nxt
            out[state].append(n)

        fail = [0] * len(goto)
        order: list[int] = []
        queue = deque(goto[0].values())
        while queue:
            r = queue.popleft()
            order.append(r)
            for c, s in goto[r].items():
                queue.append(s)
                f = fail[r]
                while f and c not in goto[f]:
                    f = fail[f]
                g = goto[f].get(c, 0)
                fail[s] = g if g != s else 0
                out[s].extend(out[fail[s]])

        table = [0] * (width * len(goto))
        for c, s in goto[0].items():
            table[c] = s * width
        for r in order:
            base = r * width
            fbase = fail[r] * width
            row = goto[r]
            for c in range(width):
                s = row.get(c)
                table[base + c] = s * width if s is not None else table[fbase + c]
        self._table = table
        self._out = {s * width: tuple(o) for s, o in enumerate(out) if o}

    def find(self, data: bytes) -> list[tuple[int, int]]:
        """Every match as (end offset, exclusive; pattern index), in order of end offset."""
        hits: list[tuple[int, int]] = []
        if not self._out:
            return hits
        table = self._table
        out = self._out
        state = 0
        i = 0
        for c in data.translate(self._classes):
            i += 1
            state = table[state + c]
            if state in out:
                for n in out[state]:
                    hits.append((i, n))
        return hits
