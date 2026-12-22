"""Secrets that a text named once, so that they are replaced wherever else they stand.

A person writes "the password is ..." once and later types only the value. The rule for secrets cannot see it there, so
the daily text remembers each value it replaced, if the value also looks like a secret by itself (`teaches`).

What is remembered is a keyed fingerprint (HMAC-SHA256), the kind, and which lengths occur. No value is stored. Who has
the file can still test a guess, so a short password is not safe from them. It therefore gets the protection of the text
itself, and it is never copied: a machine without it learns again.

A value is looked for between two boundaries: every place that does not lie between two letters or digits. That finds it
in quotes, in `user:VALUE@host`, before a full stop, after the `-p` of a command and where a line end cuts it in two. It
is not found with a letter or digit directly beside it, in another spelling (`%40` for `@`), or cut by anything but one
line end. The work grows with the length of the text, not with the number of values.
"""

import hashlib
import hmac
import json
import re
import secrets
from collections import Counter
from collections.abc import Iterable, Iterator
from itertools import combinations
from pathlib import Path
from typing import Any, Final, cast

from harness_core.credential_text import note
from harness_core.errors import HarnessError
from harness_core.files import atomic_write, read_state

__all__ = ["VERSION", "Known", "holds", "teaches", "value_of"]

VERSION: Final = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_SHORT, _LONG = 8, 200
# Small letters, capitals, digits and signs, each as what comes before the first one and the one itself. The signs that
# ordinary names are made of do not count.
_KINDS: Final = (
    r"(?=[^a-z]*+[a-z])",
    r"(?=[^A-Z]*+[A-Z])",
    r"(?=[^0-9]*+[0-9])",
    r"(?=[\w\s./:-]*+[^\w\s./:-])",
)
_MIXED: Final = re.compile("|".join(map("".join, combinations(_KINDS, 3))))
_ADDRESS: Final = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}")
_NAMED: Final = re.compile(
    r"""["'`]?[\w.\-\[\]"']{1,80}?["'`]?\s*(?::=|=>|=|:)\s*(?P<v>\S.*)""", re.DOTALL
)
_IN_ADDRESS: Final = re.compile(r"[\w+.-]+://[^\s/:@]*:(?P<v>\S+)@")
_WORD: Final = re.compile(rf"\S{{{_SHORT},}}")
_BOUNDARY: Final = re.compile(r"(?<![^\W_])|(?![^\W_])")
_BREAK: Final = re.compile(rf"(?<!\S)(\S++)[ \t\r]*+\n[ \t]*+(?=(\S{{1,{_LONG}}}))")
_FLAG: Final = "-p"


def _mixed(text: str) -> bool:
    """Whether at least three of the four kinds are in it."""
    return _MIXED.match(text) is not None


def teaches(kind: str, value: str) -> bool:
    """Whether a replaced value is remembered.

    The text must have said that it is a secret: a word that only stands near a sign-in word ("possible password")
    teaches nothing. And the value must look like one by itself: 8 to 200 characters without a blank, of at least three
    of the four kinds. That leaves out words, file names, and the ids of commits, threads and models, which have two.
    An e-mail address is never remembered, nor a web address."""
    return (
        kind != "possible password"
        and _SHORT <= len(value) <= _LONG
        and not re.search(r"\s", value)
        and "://" not in value
        and _mixed(value)
        and _ADDRESS.fullmatch(value) is None
    )


def value_of(kind: str, found: str) -> str:
    """The secret inside a place the rule replaces, which can hold a name before it or a whole address around it."""
    shape = {"generic secret": _NAMED, "dsn secret": _IN_ADDRESS}.get(kind)
    if shape and (m := shape.match(found)):
        found = m["v"]
    return found.strip("\"'`,; \n")


class Known:
    """The remembered secrets of one text folder.

    ``pending`` says that texts written before the last value was learned may still hold it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        raw = read_state(path)
        try:
            if not isinstance(raw, dict):
                raise TypeError
            state = cast(dict[str, Any], raw)
            self._key = bytes.fromhex(state["key"]) if raw else secrets.token_bytes(32)
            self._kinds = dict(cast(dict[str, str], state.get("values", {})))
            self._lengths = set(cast(list[int], state.get("lengths", [])))
            self.pending = bool(state.get("pending", False))
            if len(self._key) != 32:
                raise ValueError
        except KeyError, TypeError, ValueError:
            raise HarnessError("history_known_invalid", paths=[path]) from None
        self._fits = sum(1 << length for length in self._lengths)
        self._new: dict[str, str] = {}
        self._kept = 0

    def __len__(self) -> int:
        return len(self._kinds)

    def _print(self, value: str) -> str:
        data = value.encode("utf-8", "replace")
        return hmac.digest(self._key, data, "sha256").hex()[:32]

    def learn(self, kind: str, found: str) -> None:
        """Note a value the rule replaced. It is used only after `adopt`, so that one run treats all its texts alike."""
        value = value_of(kind, found)
        if value not in self._new and teaches(kind, value):
            if self._print(value) not in self._kinds:
                self._new[value] = kind

    def keep(self) -> None:
        """Store what was learned so far. A run that ends here leaves the cleaning to the next one."""
        if len(self._new) > self._kept:
            self._kept, self.pending = len(self._new), True
            self._save()

    def adopt(self) -> frozenset[str]:
        """Use what was learned from here on. Returns the values, which exist only in memory."""
        self.keep()
        new = frozenset(self._new)
        self._kinds |= {self._print(value): kind for value, kind in self._new.items()}
        self._lengths |= {len(value) for value in new}
        self._fits = sum(1 << length for length in self._lengths)
        self._new, self._kept = {}, 0
        return new

    def done(self) -> None:
        """Every text was cleaned with every value."""
        if self.pending:
            self.pending = False
            self._save()

    def _save(self) -> None:
        new = {self._print(value): kind for value, kind in self._new.items()}
        state = {
            "key": self._key.hex(),
            "lengths": sorted(self._lengths | {len(value) for value in self._new}),
            "values": self._kinds | new,
            "pending": self.pending,
        }
        atomic_write(self.path, json.dumps(state, sort_keys=True).encode())

    # --- finding them again ---------------------------------------------------------------------------------------------

    def clean(self, text: str, counts: Counter[str] | None = None) -> str:
        """``text`` with a note in the place of every remembered value."""
        if not self._kinds:
            return text
        out: list[str] = []
        at = 0
        for start, end, kind in sorted(
            self._places(text), key=lambda one: (one[0], -one[1])
        ):
            if start < at:
                continue
            out += (text[at:start], note(kind))
            at = end
            if counts is not None:
                counts[kind] += 1
        return "".join((*out, text[at:])) if out else text

    def _places(self, text: str) -> Iterator[tuple[int, int, str]]:
        for m in _WORD.finditer(text):
            if _mixed(m[0]):
                for start, end, kind in self._inside(m[0]):
                    yield m.start() + start, m.start() + end, kind
        yield from self._across(text)

    def _inside(self, word: str) -> Iterator[tuple[int, int, str]]:
        """Compare what lies between two boundaries, if a remembered value is as long. The boundaries ahead are one
        number, a bit for each place up to the longest value, so one step finds all lengths that fit."""
        edges = [m.start() for m in _BOUNDARY.finditer(word)]
        starts = sorted({*edges, len(_FLAG)}) if word.startswith(_FLAG) else edges
        ahead = seen = before = 0
        for start in starts:
            ahead >>= start - before
            before = start
            while seen < len(edges) and edges[seen] <= start + _LONG:
                ahead |= 1 << edges[seen] - start
                seen += 1
            fits = ahead & self._fits
            while fits:
                end = start + fits.bit_length() - 1
                fits ^= 1 << end - start
                if _mixed(value := word[start:end]):
                    if kind := self._kinds.get(self._print(value)):
                        yield start, end, kind

    def _across(self, text: str) -> Iterator[tuple[int, int, str]]:
        """Values that one line end cuts in two."""
        for m in _BREAK.finditer(text):
            tail = m[1][-_LONG:]
            word = tail + m[2]
            if len(word) >= _SHORT and _mixed(word):
                left, right = m.end(1) - len(tail), m.start(2) - len(tail)
                for start, end, kind in self._inside(word):
                    if start < len(tail) < end:
                        yield left + start, right + end, kind


def holds(data: bytes, values: Iterable[bytes]) -> bool:
    """Whether a file can hold one of ``values``, also one that a line end cuts in two. Fast, and never too few."""
    flat = data.translate(None, b" \t\r\n")
    return any(value in flat for value in values)
