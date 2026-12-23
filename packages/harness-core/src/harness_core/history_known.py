"""Secrets that a text named once, so that they are replaced wherever else they stand.

A person writes "the password is ..." once and later types only the value. The rule for secrets cannot see it there, so
the daily text remembers each value it replaced, if the value also looks like a secret by itself (`teaches`).

What is remembered of a value is a keyed fingerprint (HMAC-SHA256), its length and its kind, never the value. Who has the
file can still test a guess, so a short password is not safe from them. It therefore gets the protection of the text
itself, and it never leaves this machine.

**A value is on this list before anything else happens with the text that named it.** So no answer shows it from then on,
and nobody has to learn it again. After that it is taken out of the files. The text's state says of how many values all files
are clean (`history`), and a run that finds more on the list first cleans them all.

The list cannot be made again from the text, which only has the notes, and a source that named a value can be gone. So it
lies by itself, outside the folder of the text, whose state says which list belongs to it (`Which`). Without that one
nothing is written and nothing is shown, until a person starts a new one.

A value is looked for between two boundaries: every place that does not lie between two letters or digits. That finds it
in quotes, in `user:VALUE@host`, before a full stop, behind a flag as in `-pVALUE` and where a line end cuts it in two,
also inside a quotation. It is not found with a letter or digit directly beside it, in another spelling (`%40` for `@`), or cut by anything but one
line end. The work grows with the length of the text, not with the number of values.
"""

import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Iterable, Iterator
from itertools import combinations
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import credential_text
from harness_core.credential_text import note
from harness_core.errors import HarnessError
from harness_core.files import JSON, atomic_write, ensure_private_dir, read_state

__all__ = [
    "NO_FILE",
    "UNREADABLE",
    "VERSION",
    "Known",
    "Redactor",
    "Which",
    "holds",
    "teaches",
    "value_of",
]

# A folder or a file of ours cannot be opened. What it holds could be neither used, cleaned nor found, so everything stops.
UNREADABLE: Final = "history_text_unreadable"
# What reading gives if there is no file. Nothing that a file can hold is equal to it, so an empty one is damaged.
NO_FILE: Final = cast(JSON, ())

# All code that decides what is replaced. When it changes, the whole text is cleaned once.
VERSION: Final = hashlib.sha256(
    Path(__file__).read_bytes() + credential_text.VERSION.encode()
).hexdigest()[:16]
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
_SCHEME: Final = re.compile(r"(?i)\A[\"']?(?:basic|bearer)[ \t]+")
_IN_ADDRESS: Final = re.compile(r"[\w+.-]+://[^\s/:@]*:(?P<v>\S+)@")
_WORD: Final = re.compile(rf"\S{{{_SHORT},}}")
_BOUNDARY: Final = re.compile(r"(?<![^\W_])|(?![^\W_])")
# A quotation repeats its sign on every line.
_BREAK: Final = re.compile(rf"(?<!\S)(\S++)[ \t\r]*+\n[ \t>]*+(?=(\S{{1,{_LONG}}}))")
_FLAG: Final = re.compile("-[pPa]")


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
        and value.isprintable()
        and " " not in value
        and "://" not in value
        and _mixed(value)
        and _ADDRESS.fullmatch(value) is None
    )


def value_of(kind: str, found: str) -> str:
    """The secret inside a place the rule replaces, which can hold a name before it or a whole address around it."""
    shape = {"generic secret": _NAMED, "dsn secret": _IN_ADDRESS}.get(kind)
    if shape and (m := shape.match(found)):
        found = m["v"]
    return _SCHEME.sub("", found).strip("\"'`,; \n")


class Which(NamedTuple):
    """Which list belongs to a text: an id made from its key and its first ``values``, in the order they were learned."""

    id: str
    values: int


class _Value(NamedTuple):
    length: int
    kind: str


_PRINT: Final = re.compile(r"[0-9a-f]{32}")


class Known:
    """The remembered secrets of one text folder, in the file ``path``. ``which`` says which list has to be there. With
    ``fresh`` a new one begins, whatever is there."""

    def __init__(
        self, path: Path, which: Which | None = None, *, fresh: bool = False
    ) -> None:
        self.path = path
        self._key = secrets.token_bytes(32)
        self._values: dict[str, _Value] = {}
        # How many of them are in the file. None of a new list, whatever file is there.
        self._stored: int | None = None
        try:
            if not fresh and (raw := read_state(path, default=NO_FILE)) != NO_FILE:
                self._load(cast(dict[str, Any], raw))
            if which and self.which(which.values) != which:
                raise ValueError
        except HarnessError as exc:
            # One that cannot be opened is not lost, and a new one would forget what only this one knows.
            lost = exc.code == "state_file_invalid"
            code = "history_secrets_lost" if lost else UNREADABLE
            raise HarnessError(code, paths=[path]) from None
        except AttributeError, KeyError, TypeError, ValueError:
            raise HarnessError("history_secrets_lost", paths=[path]) from None
        self._fits = sum({1 << value.length for value in self._values.values()})
        self._new: dict[str, str] = {}

    def _load(self, state: dict[str, Any]) -> None:
        self._key = bytes.fromhex(state["key"])
        for name, length, kind in state["values"]:
            if not (_PRINT.fullmatch(name) and _SHORT <= length <= _LONG):
                raise ValueError
            self._values[name] = _Value(int(length), str(kind))
        if len(self._key) != 32 or json.dumps(state).encode() != self._whole():
            raise ValueError
        self._stored = len(self._values)

    def _whole(self) -> bytes:
        """The file, with a seal that tells whether something else changed anything in it."""
        said = json.dumps([*self._values.items()]).encode()
        seal = hmac.digest(self._key, said, "sha256").hex()
        values = [(name, *value) for name, value in self._values.items()]
        whole = {"key": self._key.hex(), "values": values, "seal": seal}
        return json.dumps(whole).encode()

    def which(self, first: int | None = None) -> Which:
        names = [*self._values][:first]
        said = hmac.digest(self._key, " ".join(names).encode(), "sha256")
        return Which(said.hex()[:16], len(names))

    def __len__(self) -> int:
        return len(self._values)

    def _print(self, value: str) -> str:
        data = value.encode("utf-8", "replace")
        return hmac.digest(self._key, data, "sha256").hex()[:32]

    def learn(self, kind: str, found: str) -> None:
        """Note a value the rule replaced. It is used from the next `use` on."""
        value = value_of(kind, found)
        if value not in self._new and teaches(kind, value):
            if self._print(value) not in self._values:
                self._new[value] = kind

    def answers(self, asked: str, text: str) -> str:
        """The kind of secret that a whole message is, or nothing. ``asked`` is the one before it, and has to end by asking
        for one or by announcing it. The value is learned like any other."""
        value = text.strip().strip("\"'`")
        kind = credential_text.asks(asked)
        if kind == "code" and credential_text.is_code(value):
            return kind
        if kind and credential_text.is_answer(kind, value) and teaches(kind, value):
            self.learn(kind, value)
            return kind
        return ""

    def use(self) -> frozenset[str]:
        """Replace from now on what was learned. Returns the new values, which exist only in memory. `save` follows at once."""
        new, self._new = self._new, {}
        for value, kind in new.items():
            self._values[self._print(value)] = _Value(len(value), kind)
            self._fits |= 1 << len(value)
        return frozenset(new)

    def save(self) -> Which:
        """Put what is used onto the list."""
        if self._stored != len(self._values):
            ensure_private_dir(self.path.parent)
            beside = self.path.with_suffix(".lost")
            if self._stored is None and self.path.exists() and not beside.exists():
                # A person starts a new one. The damaged one stays beside it.
                self.path.replace(beside)
            atomic_write(self.path, self._whole())
            self._stored = len(self._values)
        return self.which()

    # --- finding them again ---------------------------------------------------------------------------------------------

    def clean(self, text: str) -> str:
        """``text`` with a note in the place of every remembered value."""
        if not self._values:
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
        # A flag stands directly before its value, as in `-pVALUE`.
        starts = sorted({*edges, *(m.end() for m in _FLAG.finditer(word))})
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
                    if found := self._values.get(self._print(value)):
                        yield start, end, found.kind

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
    between = b" \t\r\n>"
    flat = data.translate(None, between)
    return any(value.translate(None, between) in flat for value in values)


class Redactor:
    """Replace each secret by a note that names its kind. With ``known`` it also replaces values that a text named as a
    secret before, and remembers those of this text."""

    def __init__(self, known: Known | None = None) -> None:
        self.known = known

    def spans(self, text: str) -> list[tuple[int, int, str]]:
        """The places to replace and the kind of each. Only what is clearly a secret: this text is there to be read."""
        merged: list[tuple[int, int, str]] = []
        for start, end, kind, sure in credential_text.find(text):
            if not sure:
                continue
            if self.known is not None:
                self.known.learn(kind, text[start:end])
            if merged and start < merged[-1][1]:
                first, last, kept = merged[-1]
                merged[-1] = (first, max(last, end), kept)
            else:
                merged.append((start, end, kind))
        return merged

    def _once(self, text: str) -> str:
        """Replace what the text itself shows to be a secret, and learn it. Then the values that are remembered."""
        out: list[str] = []
        at = 0
        for start, end, kind in self.spans(text):
            out += (text[at:start], note(kind))
            at = end
        done = "".join((*out, text[at:])) if out else text
        return self.known.clean(done) if self.known is not None else done

    def __call__(self, text: str) -> str:
        """The only way in which secrets are replaced, for all that is stored or shown. A note can make a secret of the words
        before it ("the code is 482 913 482913"), so this goes on until nothing is found. Doing it again changes nothing."""
        while (done := self._once(text)) != text:
            text = done
        return text
