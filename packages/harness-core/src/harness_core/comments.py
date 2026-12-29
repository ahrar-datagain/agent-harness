"""Which comments may stay, only by what a program can see of them, and how the others are taken out of a file."""

import ast
import re
import shlex
import tempfile
import warnings
from collections.abc import Iterable, Iterator, Sequence
from itertools import accumulate
from pathlib import Path
from typing import Final, NamedTuple

from harness_core.code_rules import PART, Change, Hit, scan
from harness_core.loops import last_name

RULE: Final = "arch.comment"
STAYS: Final = f"{RULE}, by hand"
"""What the listener calls one that `--fix` can't take out."""
LONGEST: Final = 100
AT_ONCE: Final = 200
"""More are only deleted if the call names their number, so that a fault of this check is seen before it's saved."""
_SAYS: Final = f"This comment has no link and no tool reads it, nor is it one line of up to {LONGEST} characters right above a definition."  # fmt: skip
KEEP: Final = "Use a clearer name, smaller function or type. Fix what the note excuses."
_REMOVE: Final = "Remove the comment with `harness verify-changed --fix PATH`."
_FIX: Final = f"{KEEP} {_REMOVE}"
_STRICT: Final = f"Explanations in comments or standalone strings cannot stay. {KEEP}"
_TRIED: Final = re.compile(r"\b(?:tried|tested|checked|verified)\b", re.I)
BY_HAND: Final = (
    "Take it out by hand. `--fix` can't, because the code beside it would change too."
)
_LINK: Final = re.compile(r"https?://\w")
_TOOL: Final = re.compile(
    r"""(?:^[\s#/*{!]*|\s(?:\#|//)\s*)(?:
    (?i:noqa|nosec|nosemgrep|nosonar|nopep8)\b | [\w-]+:\s*ignore\s*(?:\[|$) | type:\s*(?:ignore|\(.*\)\s*->|[\w.]+\[)
    | (?:pyright|basedpyright|pyrefly|mypy|ruff|pylint|flake8|isort|yapf|ty|fmt|pragma|codespell|cspell|tslint|cython|vim):
    | shellcheck\ \w+[\w-]*= | (?:gitleaks|checkov|trivy|rtl):\w | autoprefixer: | purgecss\ | harness:\ (?:allow-|commands-about) | -\*- | coding[:=] | %%
    | (?:eslint|oxlint|oxfmt|biome|stylelint|prettier|dprint|deno-lint|deno-fmt)-(?:disable|enable|ignore|env)
    | eslint\ [\w@/-]+: | globals?\ [\w$]+(?:\s*[:,]|\s*\*/) | ast-grep-ignore:(?!.*(?:arch\.comment|\bpart\.))
    | (?:istanbul|c8|v8)\ ignore | node:coverage | webpack[A-Z]\w+: | turbopack[A-Z]
    | [@\#]\ source(?:Mapping)?URL= | [@\#]__[A-Z_]+__ | <(?:reference|amd-)
    | @(?:ts-|jsx|effect-|vite-|vitest-|jest-|flow\b|format\b|generated\b|internal\b|public\b|deprecated\b)
    | @(?:type|typedef|param|returns?|property|template|satisfies|import|this|extends|implements)\s*\{
    | falls?[\s-]?through\W*$ )
    | \A\#(?:!|(?:SBATCH|PBS|BSUB|compdef|autoload|cloud-config)\b|[A-Z_]+\#\Z) | \A\{?/\*+\s*@[\w-]+\s*\*/ | \A/\*[\w@-]+\*/\Z
    | \A/\*\s*(?i:graphql|html|css|sql|glsl|wgsl)\s*\*/\Z""",
    re.M | re.X,
)
"""One line for a tool. What stands above or below it is another comment."""
_GO: Final = re.compile(r"^//(?:go:|export |line |nolint|lint:|revive:)|^// \+build")
_GO_WHOLE: Final = re.compile(
    r"^(?://\s*)?(?:(?:Unordered )?output:|Deprecated:|#\s*(?:include|cgo)\b)",
    re.I | re.M,
)
"""The lines below it are what a program has to print, or C."""
_SHELL: Final = re.compile(r"\.(?:sh|bash|zsh|ksh|bats|command)$")
_NO_SHELL: Final = re.compile(
    r"\.(?:pyi?|[cm]?[jt]sx?|go|css|j2|jinja2?|tmpl|tpl|erb|in)$"
)
_SHELL_FIRST: Final = re.compile(rb"#![^\n]*\b(?:ba|da|k|z)?sh\b")
_C: Final = re.compile(rb'[ \t]*\r?\n[ \t]*(?:import\s+)?"C"')
_WHOLE: Final = re.compile(
    r"copyright\s+(?:\(c\)|©|\d{4})|SPDX-License-Identifier|licen[sc]ed under|@licen[sc]e|@preserve|\A/\*!"
    r"|\A#\s///\s\w|\A### BEGIN INIT INFO|Code generated .*DO NOT EDIT",
    re.I,
)
"""A licence, or settings for a tool, with all lines that belong to it."""


class Red(NamedTuple):
    hit: Hit
    old: bool
    """These words stood in the file before the change already."""


def flat(lines: Iterable[str]) -> str:
    """Lines as one text in which a comment is found again together with the line before and the line after it."""
    return "".join(f"¶{' '.join(line.replace('¶', '').split())}¶" for line in lines)


class TooMany(ValueError):
    """So many comments would go at once, and nobody has named their number."""

    def __init__(self, gone: Sequence[Red], files: int, named: int) -> None:
        why = f"You named {named}." if named else f"More than {AT_ONCE} at once go only by their number."  # fmt: skip
        super().__init__(
            f"{len(gone)} comments in {files} files would go, {sum(one.old for one in gone)} of them old."
            f" Nothing was changed. {why}"
            f" Look at them first, then call `harness verify-changed --fix --comments {len(gone)}`."
        )


class _Comment(NamedTuple):
    hit: Hit
    column: int
    """-1 if something else is on its lines."""
    tool: bool


def _shell(path: str, data: bytes) -> bool:
    known = _SHELL.search(path)
    return bool(known or _SHELL_FIRST.match(data) and not _NO_SHELL.search(path))


def unhidden(
    root: Path, files: Iterable[str], found: dict[str, list[Hit]]
) -> dict[str, list[Hit]]:
    word, other = b"ast-grep-ignore", b"ast-grep-ign0re"
    some: dict[str, bytes] = {}
    names: dict[str, str] = {}
    for path in files:
        data = (root / path).read_bytes()
        if path.endswith((".py", ".pyi")):
            found.setdefault(path, [])
        script = _shell(path, data) and not _SHELL.search(path)
        if script or word in data:
            name = "script.sh" if script else Path(path).name
            some[path], names[path] = data, f"{len(some)}/{name}"
    if not some:
        return found
    with tempfile.TemporaryDirectory(prefix="comments-") as folder:
        for path, data in some.items():
            copy = Path(folder) / names[path]
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(data.replace(word, other))
        bare = scan(Path(folder), [*names.values()])
    for path in some:
        rules = [one for one in found.pop(path, []) if not one.rule.startswith(PART)]
        parts = [
            one._replace(text=one.text.replace(other.decode(), word.decode()))
            for one in bare.get(names[path], [])
            if one.rule.startswith(PART)
        ]
        if rules or parts or path.endswith((".py", ".pyi")):
            found[path] = rules + parts
    return found


def _whole(path: str, data: bytes, hits: Iterable[Hit]) -> list[_Comment]:
    """As a reader sees them: lines right below each other are one comment, unless a tool reads one of them."""
    go = path.endswith(".go")
    found: list[_Comment] = []
    parts = (one for one in hits if one.rule == PART + "comment")
    for hit in sorted(parts, key=lambda one: (one.start, -one.end)):
        last = found[-1] if found else None
        if last and hit.end <= last.hit.end:
            continue
        begin = data.rfind(b"\n", 0, hit.start) + 1
        beside = data[begin : hit.start] + data[hit.end :].split(b"\n", 1)[0]
        column = -1 if beside.strip(b"\xef\xbb\xbf \t\r") else hit.start - begin
        tool = _TOOL.search(hit.text) or go and _GO.search(hit.text)
        one = _Comment(hit, column, bool(tool))
        if (
            last
            and one[1:] == last[1:] == (max(column, 0), False)
            and hit.first == last.hit.last + 1
            and (
                go or all(some.text.startswith(("#", "//")) for some in (hit, last.hit))
            )
        ):
            text = f"{last.hit.text}\n{hit.text}"
            both = last.hit._replace(last=hit.last, end=hit.end, text=text)
            found[-1] = last._replace(hit=both)
        else:
            found.append(one)
    return found


def _edited(functions: Sequence[Hit], where: Change) -> set[int]:
    inner: dict[int, Hit] = {}
    for one in sorted(functions, key=lambda one: (one.start, -one.end)):
        inner.update(dict.fromkeys(range(one.first, one.last + 1), one))
    heads = {one.first for one in functions} - where.lines
    at = {line for line in where.at if line not in heads or line + 1 not in where.at}
    edited = {inner[line] for line in at if line in inner}
    return {line for line, owner in inner.items() if owner in edited}


def _read_for_the_map(
    path: str, text: str, hits: Sequence[Hit], whole: Sequence[_Comment]
) -> set[int]:
    from harness_core import reach

    if reach.is_program(path):
        places = reach.read(path, text).places
        lines = {at - 1 for _, ranges in places for at, _ in ranges}
        if first := re.match(r"""^(?:#!.*\n)?\s*(?:['"]use \w+['"];?\s*)?""", text):
            lines.add(text.count("\n", 0, first.end()) + 1)
    else:
        lines = {1, *(one.first - 1 for one in hits if one.rule == PART + "definition")}
    for hit, column, tool in reversed(whole):
        if tool and column >= 0 and hit.last in lines:
            lines.add(hit.first - 1)
    return lines


def _usage(path: str, data: bytes, whole: Sequence[_Comment]) -> Hit | None:
    """The first comment of a shell script says how to call it. Some scripts print it."""
    at = 0
    if _shell(path, data):
        for hit, _, tool in whole:
            if data[at : hit.start].strip():
                break
            if not tool:
                return hit
            at = hit.end
    return None


def _needed(path: str, data: bytes, hit: Hit) -> bool:
    go = path.endswith(".go")
    return bool(
        _LINK.search(hit.text)
        or _WHOLE.search(hit.text)
        or go
        and (_GO_WHOLE.search(hit.text) or _C.match(data, hit.end))
    )


def _exception(text: str) -> bool:
    return bool(_WHOLE.search(text) or _LINK.search(text) and _TRIED.search(text))


def _quoted(data: bytes, touched: set[int], where: Change) -> Iterator[Hit]:
    try:
        tree = ast.parse(data)
    except SyntaxError:
        return
    public: set[str | None] = set()
    docs: dict[ast.stmt, str] = {}
    strings: list[ast.Expr] = []
    owners = ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef
    for node in ast.walk(tree):
        if isinstance(node, owners) and ast.get_docstring(node) is not None:
            name = "" if isinstance(node, ast.Module) else node.name
            docs[node.body[0]] = name
        match node:
            case ast.Name(id="__doc__", ctx=ast.Load()):
                public.add("")
            case ast.Attribute(value=obj, attr="__doc__", ctx=ast.Load()):
                public.add(last_name(obj))
            case ast.Call(func=fn, args=[obj, *_]) if last_name(fn) == "getdoc":
                public.add(last_name(obj))
            case ast.Expr(value=value):
                while isinstance(value, ast.BinOp):
                    value = value.left
                if isinstance(value, ast.Constant):
                    value = value.value
                if isinstance(value, (str, bytes, ast.JoinedStr, ast.TemplateStr)):
                    strings.append(node)
            case _:
                continue
    offsets = list(accumulate((len(line) + 1 for line in data.split(b"\n")), initial=0))
    if data.startswith(b"\xef\xbb\xbf"):
        offsets[0] = 3
    for expr in strings:
        first, last = expr.lineno, expr.end_lineno or expr.lineno
        if expr in docs and docs[expr] in public:
            continue
        if touched.isdisjoint(range(first, last + 1)) and where.gone.keys().isdisjoint(
            range(first, last)
        ):
            continue
        start = offsets[first - 1] + expr.col_offset
        end = offsets[last - 1] + (expr.end_col_offset or 0)
        raw = data[start:end].decode("utf-8", "replace")
        if not _exception(raw):
            yield Hit(RULE, first, last, start, end, raw, _STRICT, BY_HAND)


def faults(
    path: str, data: bytes, hits: Sequence[Hit], where: Change, strict: bool = False
) -> Iterator[Hit]:
    edited = _edited([one for one in hits if one.rule == PART + "function"], where)
    if strict:
        yield from _quoted(data, edited.union(where.lines), where)
    whole = _whole(path, data, hits)
    usage = _usage(path, data, whole)
    read: set[int] | None = None
    for hit, column, tool in whole:
        lines = range(hit.first, hit.last + 1)
        if where.lines.isdisjoint(lines) and edited.isdisjoint(lines):
            continue
        if strict:
            if not tool and not _exception(hit.text):
                yield hit._replace(rule=RULE, says=_STRICT, fix=_REMOVE)
            continue
        if tool or hit is usage or _needed(path, data, hit):
            continue
        if column >= 0 and len(lines) == 1 and len(hit.text) <= LONGEST:
            if read is None:
                text = data.decode("utf-8", "replace")
                read = _read_for_the_map(path, text, hits, whole)
            if hit.first in read:
                continue
        yield hit._replace(rule=RULE, says=_SAYS, fix=_FIX)


def _without(data: bytes, red: Iterable[Red]) -> tuple[bytes, list[Red]]:
    """What stays: JSX beside other code and between two texts, where people would see another blank. And in a shell
    script what stands behind a backslash, which would join the next line."""
    gone: list[Red] = []
    for some in sorted(red, key=lambda some: some.hit.start, reverse=True):
        one = some.hit
        begin = data.rfind(b"\n", 0, one.start) + 1
        stop = data.find(b"\n", one.end)
        stop = len(data) if stop < 0 else stop
        before, after = data[begin : one.start], data[one.end : stop]
        texts = data[: one.start].rstrip()[-1:] not in b">}" and data[one.end :].lstrip()[:1] not in b"<{"  # fmt: skip
        if one.text[0] == "{" and ((before + after).strip() or texts):
            continue
        if one.text[0] == "#" and data[: one.start].rstrip().endswith(b"\\"):
            continue
        if not (before + after).strip():
            data = data[:begin] + data[stop + 1 :]
        elif not after.strip():
            data = data[:begin] + before.rstrip() + after + data[stop:]
        else:
            line = b"\n" if "\n" in one.text else b""
            data = data[: one.start] + line + data[one.end :].removeprefix(b" ")
        gone.append(some)
    return data, gone


def _code(path: str, data: bytes, hits: Iterable[Hit]) -> tuple[list[bytes], str]:
    """What a file says without its comments, and for Python its syntax tree as well."""
    left, at = b"", 0
    for hit, *_ in _whole(path, data, hits):
        left, at = left + data[at : hit.start] + b" ", hit.end
    tree = ast.dump(ast.parse(data)) if path.endswith((".py", ".pyi")) else ""
    return (left + data[at:]).split(), tree


def command(files: Iterable[str], number: int = 0, *more: str) -> str:
    """The call that takes them out, to be copied. Above `AT_ONCE` it needs their number."""
    named = ("--comments", str(number)) if number > AT_ONCE else ()
    call = shlex.join(("harness", "verify-changed", "--fix", *named, *more))
    whole = f"{call} {shlex.join(files)}"
    return (
        f"`{whole}`"
        if len(whole) < 1000
        else f"`{call}` with the files that you have changed"
    )


def can_go(
    red: dict[Path, dict[str, list[Red]]],
) -> list[tuple[Path, bytes, bytes, list[Red]]]:
    ready: list[tuple[Path, bytes, bytes, list[Red]]] = []
    for repo, found in red.items():
        files = {
            p: [r for r in rows if r.hit.fix != BY_HAND] for p, rows in found.items()
        }
        files = {p: rows for p, rows in files.items() if rows}
        if not files:
            continue
        old = {path: (repo / path).read_bytes() for path in files}
        new = {path: _without(old[path], some) for path, some in files.items()}
        with tempfile.TemporaryDirectory(prefix="comments-") as folder:
            sides = Path(folder) / "old", Path(folder) / "new"
            for path, (data, _) in new.items():
                for side, text in zip(sides, (old[path], data), strict=True):
                    (side / path).parent.mkdir(parents=True, exist_ok=True)
                    (side / path).write_bytes(text)
            was, now = (unhidden(side, files, scan(side, [*files])) for side in sides)
        for path, (data, gone) in new.items():
            before, after = was.get(path, []), now.get(path, [])
            there = {one.hit[3:6] for one in _whole(path, old[path], before)}
            try:
                with warnings.catch_warnings(action="ignore"):
                    same = _code(path, old[path], before) == _code(path, data, after)
            except SyntaxError:
                continue
            its = all(
                old[path].startswith(
                    one.hit.text.split("\n")[0].encode(), one.hit.start
                )
                for one in files[path]
            )
            if (
                gone
                and same
                and its
                and there.issuperset(one.hit[3:6] for one in files[path])
            ):
                ready.append((repo / path, old[path], data, gone))
    return ready


def delete(
    red: dict[Path, dict[str, list[Red]]], named: int = 0
) -> dict[Path, list[Red]]:
    """Take these comments out and nothing else, and say which went from which file."""
    ready = can_go(red)
    every = [one for *_, gone in ready for one in gone]
    if (named or len(every) > AT_ONCE) and named != len(every):
        raise TooMany(every, len(ready), named)
    went: dict[Path, list[Red]] = {}
    for file, before, data, gone in ready:
        if file.read_bytes() == before:
            file.write_bytes(data)
            went[file] = gone
    return went
