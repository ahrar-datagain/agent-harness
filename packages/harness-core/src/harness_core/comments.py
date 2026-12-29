import ast
import re
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from itertools import accumulate
from pathlib import Path
from typing import Final

from harness_core.code_rules import PART, Hit, scan
from harness_core.loops import last_name

RULE: Final = "arch.comment"
KEEP: Final = "Use a clearer name, smaller function or type. Fix what the note excuses."
_SAYS: Final = "Only licences, tool directives, verified external constraints with a source link and public interface contracts may stay."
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
_GO: Final = re.compile(r"^//(?:go:|export |line |nolint|lint:|revive:)|^// \+build")
_GO_WHOLE: Final = re.compile(
    r"^(?://\s*)?(?:(?:Unordered )?output:|Deprecated:|#\s*(?:include|cgo)\b)",
    re.I | re.M,
)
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


def flat(lines: Iterable[str]) -> str:
    """Lines as one text in which a comment is found again together with the line before and the line after it."""
    return "".join(f"¶{' '.join(line.replace('¶', '').split())}¶" for line in lines)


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


def _groups(path: str, data: bytes, hits: Sequence[Hit]) -> Iterator[list[Hit]]:
    go = path.endswith(".go")
    group: list[Hit] = []
    parts = (h for h in hits if h.rule == PART + "comment")
    end = 0
    for hit in sorted(parts, key=lambda h: (h.start, -h.end)):
        if hit.end <= end:
            continue
        tool = (
            _TOOL.search(hit.text)
            or go
            and _GO.search(hit.text)
            or "SPDX-License-Identifier:" in hit.text
        )
        if group and (
            tool
            or hit.first != group[-1].last + 1
            or data[end : hit.start].strip()
            or not go
            and not hit.text.startswith(("#", "//"))
        ):
            yield group
            group = []
        if not tool:
            group.append(hit)
        end = hit.end
    if group:
        yield group


def _quoted(data: bytes) -> Iterator[Hit]:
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
        start = offsets[first - 1] + expr.col_offset
        end = offsets[last - 1] + (expr.end_col_offset or 0)
        raw = data[start:end].decode("utf-8", "replace")
        yield Hit(RULE, first, last, start, end, raw, _SAYS, KEEP)


def faults(path: str, data: bytes, hits: Sequence[Hit], ours: bool) -> Iterator[Hit]:
    if ours and path.endswith((".py", ".pyi")):
        for hit in _quoted(data):
            if not (_WHOLE.search(hit.text) or _LINK.search(hit.text)):
                yield hit
    for group in _groups(path, data, hits):
        text = "\n".join(hit.text for hit in group)
        if _WHOLE.search(text):
            continue
        if path.endswith(".go") and (
            _GO_WHOLE.search(text) or _C.match(data, group[-1].end)
        ):
            continue
        for hit in group:
            if not _LINK.search(hit.text):
                yield hit._replace(rule=RULE, says=_SAYS, fix=KEEP)
