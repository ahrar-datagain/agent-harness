"""Small Markdown structure pass for source checks. Offsets index the original str.

Code regions do not overlap one another. Quote spans cover marked lines and may
contain code and links. Links cover destinations only, so a caller can still
inspect prose in the label. Reference and definition spans cover the label
without brackets. For a collapsed reference, use the visible label. Backslash
escapes are handled during recognition, without modifying the source. Unescape
an extracted label or destination once, before URL decoding.
"""

import re
import string
from collections.abc import Iterable, Iterator, Sequence, Set
from typing import Literal, NamedTuple

type Kind = Literal[
    "fence",
    "indented_code",
    "inline_code",
    "blockquote",
    "link",
    "reference",
    "definition",
    "comment",
]


class Span(NamedTuple):
    kind: Kind
    start: int
    end: int


CODE: frozenset[Kind] = frozenset({"fence", "indented_code", "inline_code"})
_QUOTE = re.compile(r"(?: {0,3}>[ \t]?)+")
_LIST = re.compile(r" {0,3}(?:[-+*]|(\d{1,9})[.)])([ \t]+)")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_RUN = re.compile(r"\\.|`+")
_ESCAPED = re.compile(r"\\([" + re.escape(string.punctuation) + r"])")
_COMMENT = re.compile("<!--")
_REF = re.compile(r"\[([^\[\]\r\n]+)\]\[([^\[\]\r\n]*)\]")
_ANGLE = re.compile(r"[ \t]*(?:\r?\n[ \t]*)?<[^<>\r\n]*>")
_AUTO = re.compile(r"<[a-zA-Z][a-zA-Z0-9+.-]*:[^\s<>]*>")
_TITLE = re.compile(r"""\s+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\([^()]*\))\s*""")
_DEF = re.compile(r"(?m)^[ \t>]*\[((?:\\.|[^\[\]\\\r\n])+)\]:[ \t]*(?:\r?\n[ \t]*)?")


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


class Fence(NamedTuple):
    marker: str
    width: int


def fence_after(
    line: str, active: Fence | None = None, *, tail: Iterable[str] = ()
) -> Fence | None:
    """Track one block fence. A streaming caller can supply remaining line chunks."""
    match = _FENCE.fullmatch(line)
    if not match:
        return active
    marker = match[1][0]
    width = len(match[1])
    info = match[2]
    extending = not info
    has_tick = "`" in info
    has_info = bool(info.strip(" \t"))
    for part in tail:
        if extending:
            rest = part.lstrip(marker)
            width += len(part) - len(rest)
            extending = not rest
            part = rest
        has_tick |= "`" in part
        has_info |= bool(part.strip(" \t"))
    if active:
        if marker == active.marker and width >= active.width and not has_info:
            return None
        return active
    if marker == "`" and has_tick:
        return None
    return Fence(marker, width)


def _list_continuation(line: str, lead: int, indent: int) -> tuple[int, str] | None:
    """Remove list indentation by column, including partially consumed tabs."""
    column = len(line[:lead].expandtabs(4))
    target = column + indent
    cut = lead
    pos = lead
    while pos < len(line) and line[pos] in " \t":
        if column < target:
            cut = pos + 1
        column += 4 - column % 4 if line[pos] == "\t" else 1
        pos += 1
    if column < target:
        return None
    return cut, " " * (column - target) + line[pos:]


def _structure(text: str) -> Iterator[Span]:
    offset = paragraph = 0
    fence: Fence | None = None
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
                fence = None
            else:
                yield from _inline(text, paragraph, offset)
            paragraph = offset
            depth = level
            indent = 0
        if quote:
            yield Span("blockquote", offset, end)
        if fence:
            continuation = _list_continuation(line, lead, indent) if indent else None
            stripped = continuation[1] if continuation else body
            fence = fence_after(stripped, fence)
            if not fence:
                yield Span("fence", paragraph, end)
                paragraph = end
        elif not body.strip():
            yield from _inline(text, paragraph, offset)
            paragraph = end
        else:
            marker = _LIST.match(body)
            if marker and paragraph < offset and not indent and marker[1]:
                # Only a list starting at one can interrupt a paragraph.
                if int(marker[1]) != 1:
                    marker = None
            initial_code = False
            if marker:
                yield from _inline(text, paragraph, offset)
                paragraph = offset
                # CommonMark list items, rule 2. At five or more columns,
                # only one separates the marker. Four belong to the code.
                # Count tabs in columns but keep source offsets in characters.
                pad = marker.start(2)
                col = len(line[: lead + pad].expandtabs(4))
                width = len(line[: lead + marker.end()].expandtabs(4)) - col
                initial_code = width >= 5
                indent = pad + (1 if initial_code else width)
                consumed = pad + 1 if initial_code else marker.end()
                lead += consumed
                body = body[consumed:]
            elif indent and (continuation := _list_continuation(line, lead, indent)):
                lead, body = continuation
            else:
                indent = 0
            fence = None if initial_code else fence_after(body)
            if fence:
                yield from _inline(text, paragraph, offset)
                paragraph = offset + lead
            elif initial_code or (
                paragraph == offset and body.expandtabs(4).startswith("    ")
            ):
                yield Span("indented_code", offset + lead, end)
                paragraph = end
            elif re.match(r" {0,3}#{1,6}(?:[ \t]|$)", body) or (
                paragraph < offset and re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*", body)
            ):
                # A heading ends the block. The next indented line cannot be
                # a hanging paragraph continuation. Isolate backticks too.
                yield from _inline(text, paragraph, offset)
                yield from _inline(text, offset, end)
                paragraph = end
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


_HIDDEN: frozenset[Kind] = CODE | frozenset[Kind]({"comment"})


def unescape(value: str) -> str:
    """Decode ASCII punctuation escapes exactly once, after slicing the source."""
    return _ESCAPED.sub(r"\1", value)


_ENTITY = re.compile(
    r"\\[\\&]|&(?:#(?:[0-9]{1,7}|[Xx][0-9a-fA-F]{1,6})|[A-Za-z][A-Za-z0-9]*);"
)


def decode_entities(prose: str) -> str:
    """Decode once in visible prose, after all offset-based markup decisions."""
    if "&" not in prose:
        return prose
    import html.entities

    def decode(match: re.Match[str]) -> str:
        value = match[0]
        if value[0] == "\\":
            return value[1:]
        if value.startswith("&#"):
            return html.unescape(value)
        return html.entities.html5.get(value[1:], value)

    return _ENTITY.sub(decode, prose)


def _regions(text: str) -> list[Span]:
    initial = sorted(_structure(text), key=lambda item: item.start)
    if "<!--" not in text:
        return initial

    # Code containing an opener takes precedence. An earlier comment can itself
    # contain apparent fence markers, so parse code again with comments hidden.
    def outside_code(code: list[Span]) -> list[Span]:
        comments: list[Span] = []
        end = 0
        for match in _COMMENT.finditer(_ESCAPED.sub("xx", mask(text, code, CODE))):
            if match.start() < end:
                continue
            close = text.find("-->", match.end())
            end = len(text) if close < 0 else close + 3
            comments.append(Span("comment", match.start(), end))
        return comments

    comments = outside_code(initial)
    if not comments:
        return initial
    # Non-space placeholders cannot create an indented block after a comment.
    chars = list(text)
    for region in comments:
        chars[region.start : region.end] = re.sub(
            r"[^\r\n]", "x", text[region.start : region.end]
        )
    code = sorted(_structure("".join(chars)), key=lambda item: item.start)
    return sorted([*outside_code(code), *code], key=lambda item: item.start)


def mask_code(text: str) -> str:
    """Mask code and HTML comments, retaining original offsets and newlines."""
    return mask(text, _regions(text), _HIDDEN)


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

    def label(start: int, end: int) -> str:
        return " ".join(unescape(text[start:end]).casefold().split())

    definitions: set[str] = set()
    for m in _DEF.finditer(plain):
        end = text.find("\n", m.end())
        found = _destination(text, m.end(), len(text) if end < 0 else end)
        if found:
            definitions.add(label(*m.span(1)))
            yield Span("definition", m.start(1), m.end(1))
            yield found
    # Unresolved adjacent brackets are ordinary prose, e.g. matrix[i][j].
    if definitions:
        for m in _REF.finditer(plain):
            start, end = m.span(2 if m[2] else 1)
            if label(start, end) in definitions:
                yield Span("reference", start, end)
    brackets = 0
    parens: list[int] = []
    label_end = -1
    active = False
    literal_end = 0
    for m in re.finditer(r"""[\[\]()<"']|\r?\n[ \t]*\r?\n""", plain):
        p = m.start()
        if p < literal_end:
            continue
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
                    # An angle destination can contain literal parentheses.
                    if angle := _ANGLE.match(plain, start):
                        literal_end = angle.end()
            case '"' | "'" if active and parens[-1] and plain[p - 1].isspace():
                # Escapes are already masked. Only a complete quoted title
                # at the outer link level shields its delimiters.
                title = _TITLE.match(plain, p - 1)
                if (
                    title
                    and plain.startswith(")", title.end())
                    and not re.search(r"\r?\n[ \t]*\r?\n", title[0])
                ):
                    literal_end = title.end()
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
    regions = _regions(text)
    regions.extend(_links(mask(text, regions, _HIDDEN)))
    return tuple(sorted(dict.fromkeys(regions), key=lambda item: item.start))
