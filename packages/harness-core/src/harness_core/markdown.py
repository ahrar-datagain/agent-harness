"""Small Markdown structure pass for source checks. Offsets index the original str.

Code regions do not overlap one another. Quote spans cover marked lines and may
contain code and links. Links cover destinations only, so a caller can still
inspect prose in the label. This module does not render Markdown.
"""

import re
from collections.abc import Iterator, Sequence, Set
from typing import Literal, NamedTuple

type Kind = Literal["fence", "indented_code", "inline_code", "blockquote", "link"]


class Span(NamedTuple):
    kind: Kind
    start: int
    end: int


CODE: frozenset[Kind] = frozenset({"fence", "indented_code", "inline_code"})
_QUOTE = re.compile(r"(?: {0,3}>[ \t]?)+")
_LIST = re.compile(r" {0,3}(?:[-+*]|\d{1,9}[.)])[ \t]+")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_RUN = re.compile(r"\\.|`+")
_ESCAPED = re.compile(r"\\.")
_AUTO = re.compile(r"<[a-zA-Z][a-zA-Z0-9+.-]*:[^\s<>]*>")
_TITLE = re.compile(r"""\s+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\([^()]*\))\s*""")
_DEF = re.compile(r"(?m)^[ \t>]*\[(?:\\.|[^\[\]\\\r\n])+\]:[ \t]*(?:\r?\n[ \t]*)?")


def _inline(text: str, start: int, end: int) -> Iterator[Span]:
    # Index the next equal run once. A missing closer never rescans a paragraph.
    runs = [m for m in _RUN.finditer(text, start, end) if text[m.start()] == "`"]
    following: dict[int, int] = {}
    last: dict[int, int] = {}
    for run in reversed(runs):
        width = run.end() - run.start()
        if width in last:
            following[run.start()] = last[width]
        last[width] = run.end()
    for run in runs:
        if run.start() >= start and run.start() in following:
            start = following[run.start()]
            yield Span("inline_code", run.start(), start)


def _structure(text: str) -> Iterator[Span]:
    offset = paragraph = 0
    fence = ""
    depth = indent = 0
    for raw in text.splitlines(keepends=True):
        end = offset + len(raw)
        line = raw.rstrip("\r\n")
        quote = _QUOTE.match(line)
        lead = quote.end() if quote else 0
        level = line.count(">", 0, lead)
        body = line[lead:]
        if fence and level > depth:
            # Further quote markers are literal content inside an open fence.
            offset = end
            continue
        if level != depth:
            if fence:
                yield Span("fence", paragraph, offset)
                fence = ""
            else:
                yield from _inline(text, paragraph, offset)
            paragraph = offset
            depth = level
            indent = 0
        if quote:
            yield Span("blockquote", offset, end)
        if fence:
            stripped = body.removeprefix(" " * indent)
            close = _FENCE.fullmatch(stripped)
            if close and close[1].startswith(fence) and not close[2].strip():
                yield Span("fence", paragraph, end)
                fence = ""
                paragraph = end
        elif not body.strip():
            yield from _inline(text, paragraph, offset)
            paragraph = end
        else:
            marker = _LIST.match(body)
            if marker:
                indent = marker.end()
                lead += indent
                body = body[indent:]
            elif indent and body.startswith(" " * indent):
                lead += indent
                body = body[indent:]
            else:
                indent = 0
            opening = _FENCE.fullmatch(body)
            if opening and not (opening[1][0] == "`" and "`" in opening[2]):
                yield from _inline(text, paragraph, offset)
                fence = opening[1]
                paragraph = offset + lead
            elif paragraph == offset and body.expandtabs(4).startswith("    "):
                yield Span("indented_code", offset + lead, end)
                paragraph = end
            elif marker or re.match(r" {0,3}#{1,6}\s", body):
                yield from _inline(text, paragraph, offset)
                paragraph = offset
        offset = end
    if fence:
        yield Span("fence", paragraph, offset)
    else:
        yield from _inline(text, paragraph, offset)


def mask(text: str, regions: Sequence[Span], kinds: Set[Kind]) -> str:
    """Replace selected regions with spaces, preserving offsets and line endings."""
    parts: list[str] = []
    cursor = 0
    for kind, start, end in regions:
        if kind in kinds and end > cursor:
            begin = max(start, cursor)
            parts.extend((text[cursor:begin], re.sub(r"[^\r\n]", " ", text[begin:end])))
            cursor = end
    return "".join(parts) + text[cursor:]


def mask_code(text: str) -> str:
    return mask(text, sorted(_structure(text), key=lambda item: item.start), CODE)


def _destination(text: str, start: int, end: int) -> Span | None:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    bracket = text.startswith("<", start)
    start += int(bracket)
    pos = start
    while pos < end:
        if text[pos] == "\\":
            pos += 2
            continue
        if (bracket and text[pos] == ">") or (not bracket and text[pos].isspace()):
            break
        pos += 1
    if pos > end or (bracket and pos == end):
        return None
    tail = pos + int(bracket)
    if tail != end and not _TITLE.fullmatch(text, tail, end):
        return None
    return Span("link", start, pos)


def _links(text: str) -> Iterator[Span]:
    # Match brackets with a stack, including parentheses inside destinations.
    # Mask escaped delimiters without changing their source width.
    plain = _ESCAPED.sub("xx", text)
    for m in _DEF.finditer(plain):
        end = text.find("\n", m.end())
        found = _destination(text, m.end(), len(text) if end < 0 else end)
        if found:
            yield found
    brackets = 0
    parens: list[int] = []
    label_end = -1
    active = False
    for m in re.finditer(r"[\[\]()]|<|\r?\n[ \t]*\r?\n", plain):
        p = m.start()
        match m[0]:
            case "[":
                brackets += 1
            case "]" if brackets:
                brackets -= 1
                label_end = p + 1
            case "(":
                start = p + 1 if label_end == p and not active else 0
                parens.append(start)
                if start:
                    active = True
            case ")" if parens:
                link_start = parens.pop()
                if link_start:
                    active = False
                    found = _destination(text, link_start, p)
                    if found:
                        yield found
            case "<" if not active:
                match = _AUTO.match(plain, p)
                if match:
                    yield Span("link", p + 1, match.end() - 1)
            case _ if m[0].endswith("\n"):
                brackets = 0
                parens.clear()
                active = False
            case _:
                pass


def spans(text: str) -> tuple[Span, ...]:
    """Typed half-open source intervals, sorted in source order."""
    regions = sorted(_structure(text), key=lambda item: item.start)
    regions.extend(_links(mask(text, regions, CODE)))
    return tuple(sorted(dict.fromkeys(regions), key=lambda item: item.start))
