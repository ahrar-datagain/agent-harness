"""Read the two portable text fields of a skill's YAML front matter.

This is not a loader. Other values are opaque, and no tag, alias or merge is
evaluated. Only ordinary top-level mapping entries are supported.
"""

import re
from typing import NamedTuple


class TextIssue(NamedTuple):
    code: str
    line: int
    field: str = ""
    reason: str = ""


_KEY = re.compile(
    r"""((?!- |--- |\.\.\. )[\w.-]+(?: +[\w.-]+)*|'[^']*'|"(?:[^"\\]|\\.)*") *:(?: +|$)"""
)
_BLOCK = re.compile(r"([|>])([+-]?[1-9]?|[1-9][+-])(?: +#.*)? *")
_NON_TEXT = re.compile(
    r"(?i:true|false|yes|no|on|off|null|~|[+-]?\.inf|\.nan)"
    r"|[+-]?(?:0[xX][a-fA-F0-9_]+|0[bB][01_]+|0[oO][0-7_]+"
    r"|(?:[0-9][0-9_]*(?:\.[0-9_]*)?|\.[0-9][0-9_]*)(?:[eE][+-]?[0-9]+)?"
    r"|[0-9][0-9_]*(?::[0-5]?[0-9])+(?:\.[0-9_]*)?)"
    r"|[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}(?:(?:[Tt]| +)[0-9]{1,2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]*)?(?: *(?:Z|[+-][0-9]{1,2}(?::[0-9]{2})?))?)?"
)
_ESCAPE = {
    "0": "\0",
    "a": "\a",
    "b": "\b",
    "t": "\t",
    "\t": "\t",
    "n": "\n",
    "v": "\v",
    "f": "\f",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    '"': '"',
    "/": "/",
    "\\": "\\",
    "N": "\x85",
    "_": "\xa0",
    "L": "\u2028",
    "P": "\u2029",
}


def _quoted(value: str) -> str:
    quote = value[0]
    out: list[str] = []
    i = 1
    while i < len(value):
        ch = value[i]
        i += 1
        if ch == quote:
            if ch == "'" and value.startswith("'", i):
                i += 1
            elif re.fullmatch(r"(?: +#.*)?", value[i:]):
                return "".join(out)
            else:
                raise ValueError
        elif ch == "\\" and quote == '"':
            if i == len(value):
                raise ValueError
            key = value[i]
            i += 1
            if key in _ESCAPE:
                ch = _ESCAPE[key]
            elif key in "xuU":
                width = {"x": 2, "u": 4, "U": 8}[key]
                digits = value[i : i + width]
                if len(digits) != width or not re.fullmatch("[0-9a-fA-F]+", digits):
                    raise ValueError
                ch = chr(int(digits, 16))
                i += width
            else:
                raise ValueError
        out.append(ch)
    raise ValueError


def _block(marker: re.Match[str], lines: list[str]) -> str:
    style, flags = marker.groups()
    indent = int(flags.strip("+-") or 0)
    # Detect indentation from the first non-empty line, never the least
    # indented one. A more-indented paragraph preserves its line breaks.
    if not indent:
        for line in lines:
            if line.strip(" "):
                indent = len(line) - len(line.lstrip(" "))
                break
    if not indent:
        raise ValueError
    padding = " " * indent
    parts: list[str] = []
    breaks = 0
    more = False
    for line in lines:
        if line.strip(" ") and not line.startswith(padding):
            raise ValueError
        data = line[indent:]
        if not data:
            breaks += 1
            continue
        if not parts and not data.strip(" ") and not flags.strip("+-"):
            raise ValueError
        indented = data.startswith((" ", "\t"))
        if parts and style == ">" and not more and not indented:
            parts.append(" " if breaks == 1 else "\n" * (breaks - 1))
        else:
            parts.append("\n" * breaks)
        parts.append(data)
        more = indented
        breaks = 1
    if "-" not in flags:
        parts.append("\n" * (breaks if "+" in flags else 1))
    return "".join(parts)


def _scalar(first: str, rest: list[str]) -> str:
    if any(line.startswith("-") for line in rest):
        raise ValueError
    marker = _BLOCK.fullmatch(first)
    if marker:
        # A dedented comment ends a block. Further content is ambiguous.
        for i, line in enumerate(rest):
            if line.startswith("#"):
                if any(s.strip() and not s.lstrip().startswith("#") for s in rest[i:]):
                    raise ValueError
                rest = rest[:i]
                break
        return _block(marker, rest)
    lines = [first, *rest]
    while lines and (not lines[-1].strip(" ") or lines[-1].lstrip(" ").startswith("#")):
        lines.pop()
    words: list[str] = []
    gap = 0
    join = False
    for raw in lines:
        line = raw.strip(" ")
        if not line:
            gap += 1
            continue
        if words:
            words.append("\n" * gap if gap or join else " ")
        gap = 0
        join = first.startswith('"') and (len(line) - len(line.rstrip("\\"))) % 2 == 1
        words.append(line[:-1] if join else line)
    value = "".join(words)
    if not value or join or "\t" in value:
        raise ValueError
    if value[0] in "'\"":
        return _quoted(value)
    if (
        value[0] in "!&*#[]{}|>@%,`"
        or re.search(r"^[-?:](?:\s|$)|:(?:\s|$)|(?:^|\s)#", value)
        or _NON_TEXT.fullmatch(value)
    ):
        raise ValueError
    return value


def _flow_end(lines: list[str], start: int, first: str, end: int) -> int:
    """Skip a collection even when its continuation is flush with the keys."""
    depth = 0
    quote = ""
    for n in range(start, end):
        line = first if n == start else lines[n]
        i = 0
        while i < len(line):
            ch = line[i]
            if quote:
                if ch == "\\" and quote == '"':
                    i += 1
                elif ch == quote:
                    quote = ""
            elif ch == "#" and (not i or line[i - 1].isspace()):
                break
            elif ch in "'\"" and (not i or line[i - 1] in "[{,: "):
                quote = ch
            elif ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
                if not depth:
                    return n + 1
            i += 1
    raise ValueError


def closing_marker(lines: list[str]) -> int | None:
    if lines[0].removeprefix("\ufeff").rstrip(" ") != "---":
        return None
    return next(
        (i for i in range(1, len(lines)) if lines[i].rstrip(" ") == "---"), None
    )


def frontmatter(text: str, name: str) -> tuple[str, range, list[TextIssue]]:
    lines = text.replace("\r\n", "\n").split("\n")
    if text.startswith("\ufeff"):
        return "", range(0), [TextIssue("skill_frontmatter", 1, reason="bom")]
    end = closing_marker(lines)
    if end is None:
        reason = "closing" if lines[0].rstrip(" ") == "---" else ""
        return "", range(0), [TextIssue("skill_frontmatter", 1, reason=reason)]
    issues: list[TextIssue] = []
    seen: set[str] = set()
    description = ""
    source = range(0)
    mismatch = 0
    i = 1
    while i < end:
        start = i
        i += 1
        if not lines[start].strip() or lines[start].lstrip().startswith("#"):
            continue
        key = _KEY.match(lines[start])
        if not key:
            return (
                "",
                range(0),
                [TextIssue("skill_frontmatter", start + 1, reason="syntax")],
            )
        field = key[1]
        first = lines[start][key.end() :]
        try:
            if field.startswith(("'", '"')):
                field = _quoted(field)
            if first.startswith(("[", "{")):
                i = _flow_end(lines, start, first, end)
        except ValueError:
            return (
                "",
                range(0),
                [TextIssue("skill_frontmatter", start + 1, reason="syntax")],
            )
        while i < end and (
            not lines[i] or lines[i].startswith((" ", "#", "- ")) or lines[i] == "-"
        ):
            i += 1
        if field in ("allowed-tools", "hooks"):
            issues.append(TextIssue("skill_automatic_action", start + 1, field))
            continue
        if field not in ("name", "description"):
            continue
        if field in seen:
            issues.append(TextIssue("skill_frontmatter", start + 1, field, "repeated"))
            continue
        seen.add(field)
        try:
            value = _scalar(first, lines[start + 1 : i])
            if not value.strip() or any(0xD800 <= ord(c) <= 0xDFFF for c in value):
                raise ValueError
        except ValueError:
            bad = next(
                (
                    n
                    for n in range(start, i)
                    if " #" in lines[n]
                    or ": " in lines[n][key.end() if n == start else 0 :]
                ),
                start,
            )
            issues.append(TextIssue("skill_frontmatter", bad + 1, field, "scalar"))
            continue
        if field == "name" and value != name:
            mismatch = start + 1
        if field == "description":
            description = value
            source = range(start, i)
    if mismatch and not any(item.field == "name" for item in issues):
        issues.append(TextIssue("skill_name_mismatch", mismatch))
    for field in ("name", "description"):
        if field not in seen:
            issues.append(TextIssue("skill_frontmatter", end + 1, field, "missing"))
    return description, source, issues
