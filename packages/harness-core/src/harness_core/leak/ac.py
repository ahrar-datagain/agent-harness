from collections import deque
from collections.abc import Sequence
from typing import final


@final
class Automaton:
    __slots__ = ("_classes", "_out", "_table", "_width", "lengths")

    def __init__(self, patterns: Sequence[bytes]) -> None:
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
