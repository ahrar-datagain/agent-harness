import re
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Final, Self

BINARY_SNIFF_BYTES: Final = 8000

SEGMENT_BYTES: Final = 1 << 20

OVERLAP_BYTES: Final = 64 << 10

MAX_BUILTIN_WIDTH: Final = 8 << 10

MIN_ENTRY_CHARS: Final = 3

TOKEN_RE: Final = re.compile(
    r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+|[^\W_\x00-\x7f]+"
)

_ASCII_KEEP_LINES: Final = b"abcdefghijklmnopqrstuvwxyz0123456789\n"
_ASCII_DROP_LINES: Final = bytes(b for b in range(128) if b not in _ASCII_KEEP_LINES)
_DROP_LINES: Final = re.compile(r"[^\w\n]+|_+")
_NEWLINE: Final = re.compile(r"\n")

_BOMS: Final = (
    (b"\xff\xfe\x00\x00", "utf-32"),
    (b"\x00\x00\xfe\xff", "utf-32"),
    (b"\xff\xfe", "utf-16"),
    (b"\xfe\xff", "utf-16"),
)


_NON_ASCII: Final = re.compile(r"[^\x00-\x7f]")
_IGNORABLE: Final = re.compile(
    r"[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2065\u3164\ufe00-\ufe0f\uffa0"
    r"\ufff0-\ufff8\U000e0000-\U000e0fff]"
)


def _ignored(c: str) -> bool:
    return unicodedata.category(c) == "Cf" or _IGNORABLE.fullmatch(c) is not None


def _normalize(text: str) -> str:
    if text.isascii():
        return text
    clean = _NON_ASCII.sub(lambda m: "" if _ignored(m[0]) else m[0], text)
    return unicodedata.normalize("NFKC", clean).replace("ʼ", "'")


def _source_columns(raw: str, normalized: str) -> Iterator[tuple[int, int]]:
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


def glue(text: str) -> str:
    if text.isascii():
        return (
            text.lower()
            .encode("ascii")
            .translate(None, _ASCII_DROP_LINES)
            .decode("ascii")
        )
    return _DROP_LINES.sub("", _normalize(text).casefold())


def _fold_char(c: str) -> str:
    if c.isascii():
        return c.lower() if c.isalnum() else ""
    return "".join(x for x in c.casefold() if x.isalnum())


JOIN_SEPARATORS: Final = frozenset("-_./:@ \t")

_QUOTES: Final = str.maketrans(
    {
        **dict.fromkeys("‘’‚‛‹›", "'"),
        **dict.fromkeys("“”„‟«»", '"'),
    }
)


def _punctuation(gap: str) -> str:
    return "".join(
        "-" if c == "−" or unicodedata.category(c) == "Pd" else c
        for c in gap.translate(_QUOTES)
        if not c.isspace()
    )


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
        raw = line
        line = _normalize(raw)
        first: set[int] = set()
        last: set[int] = set()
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
        if b > len(self.text) or a >= b:
            return False
        return (substring and self.spaces[b - 1] == self.spaces[a]) or (
            a in self.starts and b in self.ends
        )

    def required(self, a: int, b: int) -> Iterator[str]:
        for n in range(self.bad[a], self.bad[b - 1]):
            offset, value = self.gaps[n]
            yield _join_key(offset - a, value)


def newline_offsets(text: str) -> list[int]:
    return [m.start() for m in _NEWLINE.finditer(text)]


@dataclass(frozen=True, slots=True)
class Segment:
    text: str
    line: int
    col: int
    continues: bool = False


def decode(data: bytes) -> str:
    try:
        return data.decode("utf-8", "surrogatepass")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def bom_codec(head: bytes) -> str | None:
    for bom, codec in _BOMS:
        if head.startswith(bom):
            return codec
    return None


def is_binary(head: bytes) -> bool:
    return b"\0" in head[:BINARY_SNIFF_BYTES] and bom_codec(head) is None


def _char_boundary(data: bytes, at: int) -> int:
    at = max(0, min(at, len(data)))
    for _ in range(3):
        if at <= 0 or at >= len(data) or (data[at] & 0xC0) != 0x80:
            break
        at -= 1
    return at


type Reader = Callable[[int], bytes]


def segments(first: bytes, read: Reader) -> Iterator[Segment]:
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
            advance = _char_boundary(buf, cut - OVERLAP_BYTES - 2)
            if advance <= 0:
                advance = cut
            col += len(decode(buf[:advance]))
            buf = buf[advance:]


def str_reader(text: str) -> tuple[bytes, Reader]:
    data = text.encode("utf-8", "surrogatepass")
    view = memoryview(data)
    pos = 0

    def read(n: int) -> bytes:
        nonlocal pos
        out = bytes(view[pos : pos + n])
        pos += len(out)
        return out

    return read(SEGMENT_BYTES), read
