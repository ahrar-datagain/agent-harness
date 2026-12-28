"""Which comments may stay, only by what a program can see of them, and how the others are taken out of a file."""

import ast
import re
import tempfile
import warnings
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Final, NamedTuple

from harness_core.code_rules import PART, Change, Hit, scan

RULE: Final = "arch.comment"
LONGEST: Final = 100
_SAYS: Final = f"This comment has no link and no tool reads it, nor is it one line of up to {LONGEST} characters right above a definition."  # fmt: skip
_FIX: Final = "Say it with a name or a type, link it, or delete it: `harness verify-changed --fix PATH` does."  # fmt: skip
_LINK: Final = re.compile(r"https?://\w")
_TOOL: Final = re.compile(
    r"""(?:^[\s#/*{!]*|\s(?:\#|//)\s*)(?:
    noqa\b | type:\s*ignore | (?:pyright|mypy|ruff|pylint|flake8|isort|yapf|ty|fmt|pragma|codespell|cspell|tslint):
    | nosec\b | nosemgrep\b | harness:\ (?:allow-|commands-about) | -\*- | coding[:=] | %%
    | (?:eslint|oxlint|oxfmt|biome|stylelint|prettier|dprint|deno-lint|deno-fmt)-(?:disable|enable|ignore|env)
    | eslint\ [\w@/-]+: | globals?\ [\w$]+(?:\s*[:,]|\s*\*/) | ast-grep-ignore:(?!.*arch\.comment)
    | (?:istanbul|c8|v8)\ ignore | node:coverage | webpack[A-Z]\w+: | turbopack[A-Z]
    | [@\#]\ source(?:Mapping)?URL= | [@\#]__[A-Z_]+__ | <(?:reference|amd-)
    | @(?:ts-|jsx|effect-|vite-|vitest-|jest-|flow\b|format\b|generated\b|internal\b|public\b|deprecated\b)
    | @(?:type|typedef|param|returns?|property|template|satisfies|import|this|extends|implements)\s*\{
    | falls?[\s-]?through\W*$ )
    | \A\#! | \A\{?/\*+\s*@[\w-]+\s*\*/ | \A/\*[\w@-]+\*/\Z""",
    re.M | re.X,
)
"""One line for a tool. What stands above or below it is another comment."""
_GO: Final = re.compile(
    r"^//(?:go:|export |line |nolint|lint:|revive:)|^// (?:\+build|(?:Unordered )?[Oo]utput:|Deprecated:)|#include\s*[<\"]|#cgo\s",
    re.M,
)
_WHOLE: Final = re.compile(
    r"copyright\s+(?:\(c\)|©|\d{4})|SPDX-License-Identifier|licen[sc]ed under|@licen[sc]e|@preserve|\A/\*!"
    r"|\A#\s///\s\w|Code generated .*DO NOT EDIT",
    re.I,
)
"""A licence, or settings for a tool, with all lines that belong to it."""


class _Comment(NamedTuple):
    hit: Hit
    column: int
    """-1 if something else is on its lines."""
    tool: bool


def _whole(path: str, data: bytes, hits: Iterable[Hit]) -> list[_Comment]:
    """As a reader sees them: lines right below each other are one comment, unless a tool reads one of them."""
    found: list[_Comment] = []
    parts = (one for one in hits if one.rule == PART + "comment")
    for hit in sorted(parts, key=lambda one: (one.start, -one.end)):
        last = found[-1] if found else None
        if last and hit.end <= last.hit.end:
            continue
        begin = data.rfind(b"\n", 0, hit.start) + 1
        beside = data[begin : hit.start] + data[hit.end :].split(b"\n", 1)[0]
        column = -1 if beside.strip(b"\xef\xbb\xbf \t\r") else hit.start - begin
        tool = _TOOL.search(hit.text) or path.endswith(".go") and _GO.search(hit.text)
        one = _Comment(hit, column, bool(tool))
        if (
            last
            and one[1:] == last[1:] == (max(column, 0), False)
            and hit.first == last.hit.last + 1
            and "/*" not in (hit.text[:2], last.hit.text[:2])
        ):
            text = f"{last.hit.text}\n{hit.text}"
            both = last.hit._replace(last=hit.last, end=hit.end, text=text)
            found[-1] = last._replace(hit=both)
        else:
            found.append(one)
    return found


def _edited(functions: Sequence[Hit], where: Change) -> set[int]:
    """The lines of each function that the change is in, and not those of the functions around it."""
    inner: dict[int, Hit] = {}
    for one in sorted(functions, key=lambda one: (one.start, -one.end)):
        inner.update(dict.fromkeys(range(one.first + 1, one.last + 1), one))
    edited = {inner[line] for line in where.at if line in inner}
    edited.update(one for one in functions if one.first in where.lines)
    return {line for one in edited for line in range(one.first, one.last + 1)}


def _read_for_the_map(
    path: str, text: str, hits: Sequence[Hit], whole: Sequence[_Comment]
) -> set[int]:
    """The map has neither Go nor CSS. There the same places count. A line for a tool may stand in between."""
    from harness_core import reach, where_map

    parts = (one.first - 1 for one in hits if one.rule == PART + "definition")
    lines = where_map.reads(path, text) if reach.is_program(path) else {1, *parts}
    for hit, column, tool in reversed(whole):
        if tool and column >= 0 and hit.last in lines:
            lines.add(hit.first - 1)
    return lines


def faults(path: str, data: bytes, hits: Sequence[Hit], where: Change) -> Iterator[Hit]:
    edited = _edited([one for one in hits if one.rule == PART + "function"], where)
    whole = _whole(path, data, hits)
    read: set[int] = set()
    for hit, column, tool in whole:
        lines = range(hit.first, hit.last + 1)
        if where.lines.isdisjoint(lines) and edited.isdisjoint(lines):
            continue
        if tool or _LINK.search(hit.text) or _WHOLE.search(hit.text):
            continue
        if column >= 0 and len(lines) == 1 and len(hit.text) <= LONGEST:
            read = read or _read_for_the_map(path, data.decode(), hits, whole)
            if hit.first in read:
                continue
        yield hit._replace(rule=RULE, says=_SAYS, fix=_FIX)


def _without(data: bytes, gone: Iterable[Hit]) -> tuple[bytes, int]:
    """JSX beside other code stays: the blank between them is shown to people."""
    count = 0
    for one in sorted(gone, key=lambda one: one.start, reverse=True):
        begin = data.rfind(b"\n", 0, one.start) + 1
        stop = data.find(b"\n", one.end)
        stop = len(data) if stop < 0 else stop
        before, after = data[begin : one.start], data[one.end : stop]
        if not (before + after).strip():
            data = data[:begin] + data[stop + 1 :]
        elif one.text[0] == "{":
            continue
        elif not after.strip():
            data = data[:begin] + before.rstrip() + after + data[stop:]
        else:
            line = b"\n" if "\n" in one.text else b""
            data = data[: one.start] + line + data[one.end :].removeprefix(b" ")
        count += 1
    return data, count


def _code(path: str, data: bytes, hits: Iterable[Hit]) -> tuple[list[bytes], str]:
    """What a file says without its comments, and for Python its syntax tree as well."""
    left, at = b"", 0
    for hit, *_ in _whole(path, data, hits):
        left, at = left + data[at : hit.start] + b" ", hit.end
    tree = ast.dump(ast.parse(data)) if path.endswith((".py", ".pyi")) else ""
    return (left + data[at:]).split(), tree


def delete(red: dict[Path, dict[str, list[Hit]]]) -> int:
    """Take these comments out and nothing else. A file that would say something else without them stays as it is."""
    count = 0
    for repo, files in red.items():
        old = {path: (repo / path).read_bytes() for path in files}
        new = {path: _without(old[path], gone) for path, gone in files.items()}
        with tempfile.TemporaryDirectory(prefix="comments-") as folder:
            for path, (data, _) in new.items():
                (Path(folder) / path).parent.mkdir(parents=True, exist_ok=True)
                (Path(folder) / path).write_bytes(data)
            was, now = scan(repo, [*files]), scan(Path(folder), [*files])
        for path, (data, gone) in new.items():
            try:
                with warnings.catch_warnings(action="ignore"):
                    same = _code(path, old[path], was[path]) == _code(path, data, now.get(path, ()))  # fmt: skip
            except SyntaxError:
                continue
            if same and (repo / path).read_bytes() == old[path]:
                (repo / path).write_bytes(data)
                count += gone
    return count
