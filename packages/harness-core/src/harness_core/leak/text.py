"""How text is decoded, cut and normalised: the one definition every matcher shares.

The local matcher (plaintext deny-list) and the CI matcher (sealed deny-list) both read text only through this module,
so for a literal entry they see exactly the same characters and refuse exactly the same text.

Terms:

- **fold**: drop invisible formatting, then NFKC, then casefold, then keep only alphanumeric characters. An entry's normal form is ``fold(entry)``;
  every separator-joined spelling of it (``a-b``, ``a_b``, ``a.b``, ``aB``, ``a b``) folds to the same key.
- **glued stream**: a text's lines, each folded (whitespace removed too), joined with ``\\n``.
- **join**: what lies between two neighbouring glued characters in the original line. Empty, one separator and
  runs of blanks are always eligible. Other joins must match the entry's own punctuation at that offset, ignoring
  blanks and folding quote and dash styles. A match may not combine punctuation from different entries.
- **substring rule**: within a run, strict accepts matches inside words. Product requires token boundaries
  except where the literal explicitly opens an edge with a star.
- **n-gram rule**: a match that crosses a space or tab must start at a token start and end at a token end.
- **token**: camelCase parts, digit runs and runs of other letters (`TOKEN_RE`).
"""

import re
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Final, Self

BINARY_SNIFF_BYTES: Final = 8000
"""git's rule for a binary file: a NUL byte in the first 8000 bytes (``buffer_is_binary``, ``FIRST_FEW_BYTES`` in git's
``xdiff-interface.c``). Using git's own rule means the engine and ``git diff`` agree on what is binary."""

SEGMENT_BYTES: Final = 1 << 20
"""Text is matched in segments of complete lines of at most this size, so memory stays O(1 MiB) whatever the input."""

OVERLAP_BYTES: Final = 64 << 10
"""A line longer than `SEGMENT_BYTES` is matched in windows that overlap by this much. Every built-in pattern matches
at most `MAX_BUILTIN_WIDTH` characters (tested), so no built-in match is lost at a seam."""

MAX_BUILTIN_WIDTH: Final = 8 << 10
"""The widest match any built-in pattern can make, in characters. Must stay below `OVERLAP_BYTES`."""

MIN_ENTRY_CHARS: Final = 3
"""A literal deny-list entry must fold to at least this many characters. One or two letters would match almost any
text as a substring, so such an entry is refused at load with its line number (use ``re:`` for a short word)."""

TOKEN_RE: Final = re.compile(
    r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+|[^\W_\x00-\x7f]+"
)
"""Tokens: an acronym before a capitalised word (``HTTP``Server), a word, an acronym, a digit run, or a run of other
alphanumerics. Every alphanumeric character belongs to exactly one token."""

_ASCII_KEEP_LINES: Final = b"abcdefghijklmnopqrstuvwxyz0123456789\n"
_ASCII_DROP_LINES: Final = bytes(b for b in range(128) if b not in _ASCII_KEEP_LINES)
_ASCII_DROP_ALL: Final = _ASCII_DROP_LINES + b"\n"
_DROP_LINES: Final = re.compile(r"[^\w\n]+|_+")
_DROP_ALL: Final = re.compile(r"[\W_]+")
_NEWLINE: Final = re.compile(r"\n")

_BOMS: Final = (
    (b"\xff\xfe\x00\x00", "utf-32"),
    (b"\x00\x00\xfe\xff", "utf-32"),
    (b"\xff\xfe", "utf-16"),
    (b"\xfe\xff", "utf-16"),
)


_NON_ASCII: Final = re.compile(r"[^\x00-\x7f]")
# Default-ignorable marks, fillers and reserved ranges outside category Cf.
_IGNORABLE: Final = re.compile(
    r"[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2065\u3164\ufe00-\ufe0f\uffa0"
    r"\ufff0-\ufff8\U000e0000-\U000e0fff]"
)


def _ignored(c: str) -> bool:
    return unicodedata.category(c) == "Cf" or _IGNORABLE.fullmatch(c) is not None


def _normalize(text: str) -> str:
    """One literal normalization for loading, sealing, candidate search and verification."""
    if text.isascii():
        return text
    clean = _NON_ASCII.sub(lambda m: "" if _ignored(m[0]) else m[0], text)
    # U+02BC is a modifier letter, so make it a quote before tokenization.
    return unicodedata.normalize("NFKC", clean).replace("ʼ", "'")


def _source_columns(raw: str, normalized: str) -> Iterator[tuple[int, int]]:
    """Map normalized characters to half-open source columns in linear time.

    Both sides have the same decomposition. One source character can supply
    several output characters and one composed character can consume several.
    Keep a combining sequence together even if its marks were reordered.
    """
    if raw == normalized:
        for i in range(len(raw)):
            yield i, i + 1
        return
    units: list[int] = []
    ends: dict[int, int] = {}
    base = 0
    for i, c in enumerate(raw):
        if not c.isascii() and _ignored(c):
            continue
        for atom in unicodedata.normalize("NFKD", c):
            if unicodedata.combining(atom) and units:
                ends[base] = i + 1
            else:
                base = i
            units.append(base)
    pos = 0
    for c in normalized:
        start = units[pos]
        pos += len(unicodedata.normalize("NFKD", c))
        last = units[pos - 1]
        yield start, ends.get(last, last + 1)


def fold(text: str) -> str:
    """The normal form of a piece of text: NFKC, casefolded, alphanumerics only."""
    if text.isascii():
        return (
            text.lower()
            .encode("ascii")
            .translate(None, _ASCII_DROP_ALL)
            .decode("ascii")
        )
    return _DROP_ALL.sub("", _normalize(text).casefold())


def glue(text: str) -> str:
    """The glued stream of a text: each line folded, lines kept apart by ``\\n``."""
    if text.isascii():
        return (
            text.lower()
            .encode("ascii")
            .translate(None, _ASCII_DROP_LINES)
            .decode("ascii")
        )
    return _DROP_LINES.sub("", _normalize(text).casefold())


def token_count(text: str) -> int:
    """How many tokens a text has (S10's ``<subtoken count>``)."""
    return sum(1 for _ in TOKEN_RE.finditer(_normalize(text)))


def _fold_char(c: str) -> str:
    if c.isascii():
        return c.lower() if c.isalnum() else ""
    return "".join(x for x in c.casefold() if x.isalnum())


JOIN_SEPARATORS: Final = frozenset("-_./:@ \t")
"""A single one of these may join any two letters, regardless of entry spelling."""

_QUOTES: Final = str.maketrans(
    {
        **dict.fromkeys("‘’‚‛‹›", "'"),
        **dict.fromkeys("“”„‟«»", '"'),
    }
)


def _punctuation(gap: str) -> str:
    """The gap has already passed through the same normalization as its letters."""
    return "".join(
        "-" if c == "−" or unicodedata.category(c) == "Pd" else c
        for c in gap.translate(_QUOTES)
        if not c.isspace()
    )


# Product treats adjacent letters in these scripts as possible word edges.
# Block names include the extensions from this interpreter's Unicode tables.
_UNSPACED: Final = (
    "CJK Unified Ideographs",
    "CJK Compatibility Ideographs",
    "CJK Symbols and Punctuation",
    "Hiragana",
    "Katakana",
    "Kana ",
    "Small Kana",
    "Hangul",
    "Thai",
    "Lao",
    "Khmer",
    "Myanmar",
)


def _unspaced(c: str) -> bool:
    return (
        not c.isascii() and c.isalpha() and unicodedata.block(c).startswith(_UNSPACED)
    )


def _word_edge(line: str, i: int, previous: str, gap: list[str]) -> bool:
    """Compare original case before folding, including the last capital of an acronym."""
    if not previous or (
        gap and any(not unicodedata.category(mark).startswith("M") for mark in gap)
    ):
        return True
    c = line[i]
    if previous.isdigit() != c.isdigit() or _unspaced(previous) or _unspaced(c):
        return True
    if previous in "nrt" and i >= 2 and line[i - 2] == "\\":
        return True
    return c.isupper() and (
        previous.islower()
        or (previous.isupper() and i + 1 < len(line) and line[i + 1].islower())
    )


type Profile = frozenset[str]


def _join_key(offset: int, value: str) -> str:
    return f"{offset}:{value}"


@dataclass(frozen=True, slots=True)
class GluedLine:
    """One line's glued characters, with where each came from: built only for lines that hold a candidate match.

    ``cols[k]`` and the exclusive stop give original columns of glued character ``k``. ``bad[k]`` counts the joins
    before glued characters 1..k that need entry evidence in `gaps`. `spaces[k]` counts joins containing blanks. ``starts`` are
    the glued indices where a token starts; ``ends`` the glued indices (exclusive) where a token ends.
    """

    text: str
    cols: tuple[int, ...]
    stops: tuple[int, ...]
    bad: tuple[int, ...]
    spaces: tuple[int, ...]
    gaps: tuple[tuple[int, str], ...]
    starts: frozenset[int]
    ends: frozenset[int]

    @classmethod
    def build(
        cls, line: str, *, capture: set[str] | None = None, product: bool = False
    ) -> Self:
        """Optionally capture an entry's own joins, including generic single separators."""
        raw = line
        line = _normalize(raw)
        first: set[int] = set()
        last: set[int] = set()
        # Token counts in the sealed format and strict scans use the original grammar.
        if not product:
            for m in TOKEN_RE.finditer(line):
                first.add(m.start())
                last.add(m.end() - 1)
        previous = ""
        chars: list[str] = []
        cols: list[int] = []
        stops: list[int] = []
        bad: list[int] = []
        spaces: list[int] = []
        starts: set[int] = set()
        ends: set[int] = set()
        gap: list[str] = []
        gaps: list[tuple[int, str]] = []
        columns = _source_columns(raw, line)
        for i, c in enumerate(line):
            start, stop = next(columns)
            f = _fold_char(c)
            if not f:
                gap.append(c)
                continue
            if product:
                if _word_edge(line, i, previous, gap):
                    if chars:
                        ends.add(len(chars))
                    starts.add(len(chars))
                previous = c
            # A combining mark can casefold to a letter, e.g. U+0345.
            elif i in first or not c.isalnum():
                starts.add(len(chars))
            for j, x in enumerate(f):
                if not chars:
                    bad.append(0)
                    spaces.append(0)
                else:
                    blank = False
                    if gap and not j:
                        joined = "".join(gap)
                        blank = joined.isspace()
                        if not blank and (
                            capture is not None or joined not in JOIN_SEPARATORS
                        ):
                            blank = any(c.isspace() for c in joined)
                            punctuation = _punctuation(joined)
                            if capture is not None:
                                capture.add(_join_key(len(chars), punctuation))
                            if joined not in JOIN_SEPARATORS:
                                gaps.append((len(chars), punctuation))
                    bad.append(len(gaps))
                    spaces.append(spaces[-1] + blank)
                chars.append(x)
                cols.append(start)
                stops.append(stop)
            gap = []
            if not product and (i in last or not c.isalnum()):
                ends.add(len(chars))
        if product and chars:
            ends.add(len(chars))
        return cls(
            "".join(chars),
            tuple(cols),
            tuple(stops),
            tuple(bad),
            tuple(spaces),
            tuple(gaps),
            frozenset(starts),
            frozenset(ends),
        )

    def token_bounds(self, a: int, b: int, *, substring: bool) -> bool:
        """Crossing any blank requires whole tokens, even in a punctuated join."""
        if b > len(self.text) or a >= b:
            return False
        return (substring and self.spaces[b - 1] == self.spaces[a]) or (
            a in self.starts and b in self.ends
        )

    def required(self, a: int, b: int) -> Iterator[str]:
        """Only joins that cannot be crossed by default need verification."""
        for n in range(self.bad[a], self.bad[b - 1]):
            offset, value = self.gaps[n]
            yield _join_key(offset - a, value)


def newline_offsets(text: str) -> list[int]:
    """Offsets of every ``\\n`` in ``text`` (found by the regex engine, not a Python loop)."""
    return [m.start() for m in _NEWLINE.finditer(text)]


@dataclass(frozen=True, slots=True)
class Segment:
    """Complete lines (or one window of a very long line). ``line`` is the 1-based number of its first line; ``col`` is
    the 0-based column, within that line, of its first character (non-zero only for a long line's later windows)."""

    text: str
    line: int
    col: int
    continues: bool = False


def decode(data: bytes) -> str:
    """UTF-8, or latin-1 when the bytes are not UTF-8 (lossless: every byte becomes one character). Callers cut on
    newlines or character boundaries, so a multi-byte character is never split between two calls."""
    try:
        return data.decode("utf-8", "surrogatepass")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def bom_codec(head: bytes) -> str | None:
    """The codec a UTF-16 or UTF-32 byte-order mark names, or None."""
    for bom, codec in _BOMS:
        if head.startswith(bom):
            return codec
    return None


def is_binary(head: bytes) -> bool:
    """git's rule: a NUL in the first 8000 bytes. UTF-16 and UTF-32 text with a BOM is text, not binary."""
    return b"\0" in head[:BINARY_SNIFF_BYTES] and bom_codec(head) is None


def _char_boundary(data: bytes, at: int) -> int:
    """The largest offset <= ``at`` that does not split a UTF-8 character (at most 3 steps back)."""
    at = max(0, min(at, len(data)))
    for _ in range(3):
        if at <= 0 or at >= len(data) or (data[at] & 0xC0) != 0x80:
            break
        at -= 1
    return at


type Reader = Callable[[int], bytes]
"""Reads up to n bytes; returns b"" at the end."""


def segments(first: bytes, read: Reader) -> Iterator[Segment]:
    """Cut a byte stream (its first bytes already read into ``first``) into segments of complete lines of at most
    `SEGMENT_BYTES`; a longer line becomes overlapping windows. Memory stays O(`SEGMENT_BYTES`)."""
    buf = first
    eof = False
    line = 1
    col = 0
    while True:
        while not eof and len(buf) < SEGMENT_BYTES:
            more = read(SEGMENT_BYTES)
            if not more:
                eof = True
            else:
                buf += more
        if not buf:
            return
        nl = buf.rfind(b"\n", 0, SEGMENT_BYTES)
        if nl >= 0:
            chunk = buf[: nl + 1]
            yield Segment(decode(chunk), line, col)
            line += chunk.count(b"\n")
            col = 0
            buf = buf[nl + 1 :]
        elif eof and len(buf) <= SEGMENT_BYTES:
            yield Segment(decode(buf), line, col)
            return
        else:
            cut = _char_boundary(buf, SEGMENT_BYTES)
            yield Segment(decode(buf[:cut]), line, col, continues=True)
            # Even a maximum-width literal needs a neighbour at each edge.
            advance = _char_boundary(buf, cut - OVERLAP_BYTES - 2)
            if advance <= 0:
                advance = cut
            col += len(decode(buf[:advance]))
            buf = buf[advance:]


def str_reader(text: str) -> tuple[bytes, Reader]:
    """A byte reader over a str, for `segments`. Lone surrogates (from JSON, say) pass through unchanged."""
    data = text.encode("utf-8", "surrogatepass")
    view = memoryview(data)
    pos = 0

    def read(n: int) -> bytes:
        nonlocal pos
        out = bytes(view[pos : pos + n])
        pos += len(out)
        return out

    return read(SEGMENT_BYTES), read
