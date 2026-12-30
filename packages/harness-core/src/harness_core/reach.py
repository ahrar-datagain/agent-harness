import math
import os
import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Final, NamedTuple

from harness_core import calm_git, screen
from harness_core.errors import HarnessError

if TYPE_CHECKING:
    from ast_grep_py import SgNode

type Key = tuple[str, str]
type Lines = tuple[int, int]

SHOWN: Final = 20
ASKED: Final = 3
MANY: Final = 100
UNSEEN: Final = (
    "what is in a text of its own (SQL, templates, settings), in another repository or in other languages",
    "a place that has no rare name in common with the changed ones, such as a table that nobody thought of",
    "what two answers tell together, and what is wrong inside a place that you have changed yourself",
    "a single method in TypeScript and JavaScript: there a class is one place",
)

HINTS: Final = {
    "reach_commit_unknown": "Git does not know one of these commits here. Fetch it first, or name another one.",
    "reach_no_common_commit": "These two have no commit in common, so nobody can say what was changed.",
    "reach_nothing_above": "No commit to look at: the second one has nothing that the first one doesn't have. Commit your work first, or "
    "turn the two around if they are the wrong way round.",
    "reach_no_repository": "Git finds no checkout here.",
    "reach_no_start": "Nobody knows here where this work began. Say it: harness reach BASE..HEAD",
    "leak_git_failed": "Git gave no answer. If this checkout was fetched without all files (a partial clone), fetch them first.",
}

_CODE: Final = tuple("py pyi ts tsx mts cts js jsx mjs cjs".split())
_TEST: Final = re.compile(
    r"(?:^|/)(?:tests?|__tests__|__mocks__|e2e|fixtures|node_modules|vendor|dist|build)/"
    r"|(?:^|/)(?:test_[^/]*|conftest)\.pyi?$|_test\.py$|\.(?:test|spec|stories|d|min|generated)\.[cm]?[jt]sx?$"
)
LARGEST: Final = 2_000_000

_TOLD: Final = "\x01"
_NAME: Final = re.compile(r"(?<![\w$])\x01?[A-Za-z_$][\w$]{3,63}+(?![\w$])")
_WORD: Final = re.compile(r"(?<![\w$])[A-Za-z_$][\w$]{3,63}+(?![\w$])")
_CAMEL: Final = re.compile(r"[a-z][A-Z]")
_CALL: Final = re.compile(
    r"\b(?:Depends|Security)\(\s*+([A-Za-z_]\w{3,63}+)|@([A-Za-z_]\w{3,63}+)"
    r"|(?<![\w$])([A-Za-z_$][\w$]{3,63}+)(?:<[^<>()\n]{1,80}>)?\("
)
_PYTHON: Final = re.compile(r"\s*(?:async +def|def|class) +(\w+)")
_BLOCK: Final = re.compile(r"(?:if|elif|else|try|except|finally|with|for|while|match|async)\b")
_VALUE: Final = re.compile(r"([A-Za-z_]\w*) *[:=](?!=)")
_TYPE_ALIAS: Final = re.compile(r"type[ \t]+([^\W\d]\w*)(?:[ \t]*\[.*\])?[ \t]*=(?!=)")
_SCRIPT: Final = re.compile(
    r"(?:export +)?(?:default +)?(?:declare +)?(?:abstract +)?(?:async +)?"
    r"(?:function\*?|class|interface|type|enum|const|let|var|namespace) +([A-Za-z_$][\w$]*)"
)
_ROUTE: Final = re.compile(r"([A-Za-z_$][\w$]*\.(?:get|post|put|patch|delete|use|all)\(\s*[\"'`][^\"'`\s]*)")

_PLAIN_PYTHON: Final = re.compile(
    r"""\#[^\n]*+
    |\"{3}[^"\\]*+(?:(?:\\.|"(?!""))[^"\\]*+)*+(?:"{3}|\Z)
    |'{3}[^'\\]*+(?:(?:\\.|'(?!\'\'))[^'\\]*+)*+(?:'{3}|\Z)
    |"[^"\\\n]*+(?:\\.[^"\\\n]*+)*+(?:"|(?=\n)|\Z)
    |'[^'\\\n]*+(?:\\.[^'\\\n]*+)*+(?:'|(?=\n)|\Z)""",
    re.S | re.X,
)
_PLAIN_SCRIPT: Final = re.compile(
    r"""//[^\n]*+
    |/\*[^*]*+(?:\*(?!/)[^*]*+)*+(?:\*/|\Z)
    |"[^"\\\n]*+(?:\\.[^"\\\n]*+)*+(?:"|(?=\n)|\Z)
    |'[^'\\\n]*+(?:\\.[^'\\\n]*+)*+(?:'|(?=\n)|\Z)
    |`(?:[^`\\$]++|\\.|\$\{(?:[^{}`"'\\]|"[^"\\\n]{0,200}+"|'[^'\\\n]{0,200}+'|`[^`\\]{0,300}+`|\{[^{}`"'\\]{0,300}+\}){0,200}+\}|\$)*+(?:`|\Z)
    |(?P<before>(?:=>|[(,=:\[!&|?{;]|\breturn\b)\s*+)/(?![*/])(?:[^/\\\n\[]|\\.|\[(?:[^\]\\\n]|\\.){0,99}+\]){1,499}+/""",
    re.S | re.X,
)
_HUNK: Final = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)

_RARE: Final = 40
_USUAL: Final = 150
_CALLED: Final = 60
_RELATIVES: Final = 25
_WEIGHTS: Final = {"relative": 1.0, "rare": 1.0, "lines": 1.0, "calls": 0.5}
_SAME_FILE: Final = 0.3


class Load(NamedTuple):
    path: str
    names: tuple[tuple[str, str], ...]
    namespace: str
    top: bool

    def targets(self) -> tuple[str, ...]:
        if is_program(self.path):
            return (self.path,)
        return tuple(f"{self.path}.{ext}" for ext in _CODE if not ext.startswith("py"))


class Place(NamedTuple):
    path: str
    name: str
    line: int
    names: frozenset[str]
    told: frozenset[str]
    loads: tuple[Load, ...] = ()
    local: frozenset[str] = frozenset()


class Found(NamedTuple):
    path: str
    name: str
    line: int
    like: str
    like_path: str
    shares: tuple[str, ...]


class Reach(NamedTuple):
    base: str
    tip: str
    commits: int
    changed: list[Place]
    places: int
    files: int
    new: list[tuple[str, int]]
    found: list[Found]


def is_program(path: str) -> bool:
    return path.rpartition(".")[2].lower() in _CODE


def is_beside(path: str) -> bool:
    return bool(_TEST.search(path))


def is_code(path: str) -> bool:
    return is_program(path) and not is_beside(path)


def _is_python(path: str) -> bool:
    return path.lower().endswith((".py", ".pyi"))


def _words(found: re.Match[str]) -> str:
    if found.lastgroup:
        return found[found.lastgroup] + '""'
    said = found[0]
    lines = said.count("\n")
    if said[0] in "#/":
        return "\n" * lines
    some: list[str] = _WORD.findall(said)
    if lines or " " in said:
        some = [one for one in some if "_" in one or _CAMEL.search(one)]
    return '"' + " ".join([_TOLD + one for one in some]) + '"' + '\n "' * lines


def _plain(path: str, text: str) -> str:
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", " ")
    rule = _PLAIN_PYTHON if _is_python(path) else _PLAIN_SCRIPT
    return rule.sub(_words, text)


def apart(path: str, text: str) -> Iterator[re.Match[str]]:
    return (_PLAIN_PYTHON if _is_python(path) else _PLAIN_SCRIPT).finditer(text)


_ASKS_PYTHON: Final = re.compile(r"\{([^{}\n]+)\}")
_ASKS_SCRIPT: Final = re.compile(r"\$\{([^{}\n]+)\}")


def bare(path: str, text: str) -> str:

    def blank(some: str) -> str:
        return re.sub(r"[^\n]", " ", some)

    def without(found: re.Match[str]) -> str:
        said = found[0]
        if found.lastgroup:
            before = found[found.lastgroup]
            return before + blank(said[len(before) :])
        asks = _ASKS_SCRIPT if said[0] == "`" else _ASKS_PYTHON if text[found.start() - 1 : found.start()] in ("f", "F") else None
        if not asks:
            return blank(said)
        at, kept = 0, ""
        for one in asks.finditer(said):
            kept += blank(said[at : one.start(1)]) + one[1]
            at = one.end(1)
        return kept + blank(said[at:])

    return (_PLAIN_PYTHON if _is_python(path) else _PLAIN_SCRIPT).sub(without, text)


def _python_remarks(text: str) -> Iterator[tuple[int, int]]:
    import io
    import tokenize

    offsets = [0, 0, *(m.end() for m in re.finditer("\n", text))]
    start = end = 0
    literal = True
    try:
        for kind, _, (line, column), (last, stop), _ in tokenize.generate_tokens(io.StringIO(text).readline):
            if kind == tokenize.COMMENT:
                yield offsets[line] + column, offsets[last] + stop
                continue
            if kind in (
                tokenize.NL,
                tokenize.INDENT,
                tokenize.DEDENT,
                tokenize.ENDMARKER,
            ):
                continue
            if kind == tokenize.NEWLINE:
                if literal and end:
                    yield start, end
                literal, end = True, 0
            elif literal and kind == tokenize.STRING:
                if not end:
                    start = offsets[line] + column
                end = offsets[last] + stop
            else:
                literal = False
    except tokenize.TokenError, IndentationError:
        for part in _PLAIN_PYTHON.finditer(text):
            if part[0].startswith("#"):
                yield part.span()


def _script_root(path: str, text: str) -> SgNode:
    from ast_grep_py import SgRoot

    language = "javascript"
    if path.lower().endswith((".ts", ".cts", ".mts")):
        language = "typescript"
    elif path.lower().endswith(".tsx"):
        language = "tsx"
    return SgRoot(text, language).root()


def _script_remarks(path: str, text: str) -> Iterator[tuple[int, int]]:
    from ast_grep_py import Rule

    literals: list[Rule] = [{"kind": "string"}, {"kind": "template_string"}]
    rules: list[Rule] = [
        {"kind": "comment"},
        {"kind": "hash_bang_line"},
        {"kind": "expression_statement", "has": {"any": literals}},
    ]
    for node in _script_root(path, text).find_all(any=rules):
        if node.kind() == "expression_statement":
            if node.text()[1:].startswith("use ") or node.find(kind="template_substitution"):
                continue
        span = node.range()
        yield span.start.index, span.end.index


def uncommented(path: str, text: str) -> str:
    text = text.removeprefix("\ufeff")
    spans = _python_remarks(text) if _is_python(path) else _script_remarks(path, text)
    kept: list[str] = []
    at = 0
    for a, b in sorted(spans):
        if a < at:
            continue
        kept.append(text[at:a])
        if lines := text.count("\n", a, b):
            kept.append("\n" * lines)
        elif a and b < len(text) and not text[a - 1].isspace() and not text[b].isspace():
            kept.append(" ")
        at = b
    kept.append(text[at:])
    return "".join(kept)


def _brackets(line: str) -> int:
    return sum(line.count(one) for one in "([{") - sum(map(line.count, ")]}"))


def _python(lines: Sequence[str]) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    inside: str | None = None
    body, above, depth, brackets = 0, 0, 0, 0
    for n, line in enumerate(lines, 1):
        if line[:1] in ("", " ", "\t") and (inside is None and not above):
            continue
        if brackets > 0 and line[:1] in (" ", "\t", ")", "]", "}"):
            brackets += _brackets(line)
            continue
        if line.startswith(' "'):
            continue
        bare = line.lstrip()
        if not bare or bare[0] in ")]}":
            continue
        indent = len(line[: len(line) - len(bare)].expandtabs())
        if indent and inside is not None and not body:
            body = indent
        if indent not in (0, body) or above and indent > depth:
            continue
        if bare[0] == "@":
            above, depth = above or n, indent
            inside = inside if indent else None
            continue
        named = _PYTHON.match(line)
        if indent and named:
            found.append((above or n, f"{inside}.{named[1]}" if inside else named[1]))
        elif indent:
            if found[-1][1] != inside:
                found.append((n, inside or ""))
        else:
            inside, body, brackets = None, 0, 0
            if named:
                if bare.startswith("class"):
                    inside, brackets = named[1], _brackets(line)
                found.append((above or n, named[1]))
            elif _BLOCK.match(bare):
                inside, brackets = "", _brackets(line)
                found.append((n, ""))
            else:
                value = _VALUE.match(line) or _TYPE_ALIAS.match(line)
                found.append((n, value[1] if value else ""))
        above = 0
    return found


def _script(lines: Sequence[str], raw: Sequence[str]) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    above = 0
    for n, line in enumerate(lines, 1):
        if not line or line[0] in " \t)]}>|&?:.=":
            continue
        if line[0] == "@":
            above = above or n
            continue
        name = ""
        if named := _SCRIPT.match(line):
            name = named[1]
        elif line.startswith("export default"):
            name = "default"
        elif route := _ROUTE.match(raw[n - 1]):
            name = re.sub(r"\(\s*[\"'`]", " ", route[1])
        found.append((above or n, name))
        above = 0
    return found


def _loads(path: str, text: str, local: dict[int, set[str]]) -> dict[int, list[Load]]:
    found = defaultdict[int, list[Load]](list)
    if not re.search(r"\bimport\s*\(", text):
        return found
    root = _script_root(path, text)
    for call in root.find_all(kind="call_expression", has={"kind": "import"}):
        args = call.field("arguments")
        target = next((x for x in args.named_children() if x.kind() != "comment"), None) if args else None
        if not target or target.kind() not in ("string", "template_string") or target.find(kind="template_substitution"):
            continue
        spec = target.text()[1:-1]
        if not spec.startswith("."):
            continue
        source = posixpath.normpath(posixpath.join(posixpath.dirname(path), spec))
        names, namespace = dict[str, str](), ""
        parent = call.parent()
        while parent and parent.kind() in ("await_expression", "parenthesized_expression"):
            parent = parent.parent()
        line = call.range().start.line + 1
        top = False
        if parent and parent.kind() == "variable_declarator" and (binding := parent.field("name")):
            line = parent.range().start.line + 1
            top = not any(node.kind() in ("statement_block", "arrow_function") for node in parent.ancestors())
            if binding.kind() == "object_pattern":
                for item in binding.named_children():
                    if item.kind() == "shorthand_property_identifier_pattern":
                        names[item.text()] = item.text()
                    elif (key := item.field("key")) and (value := item.field("value")):
                        names[value.text()] = key.text()
            elif binding.kind() == "identifier":
                namespace = binding.text()
        elif parent and parent.kind() == "member_expression" and (prop := parent.field("property")):
            names[prop.text()] = prop.text()
        found[line].append(Load(source, tuple(names.items()), namespace, top))
    if any(link.top for row in found.values() for link in row):
        for declaration in root.find_all(any=[{"kind": "formal_parameters"}, {"kind": "variable_declarator"}]):
            binding = declaration.field("name") or declaration
            for term in binding.find_all(any=[{"kind": "identifier"}, {"kind": "shorthand_property_identifier_pattern"}]):
                local.setdefault(term.range().start.line + 1, set()).add(term.text())
    return found


class File(NamedTuple):
    lines: list[str]
    places: list[tuple[Place, list[Lines]]]


def read(path: str, text: str) -> File:
    lines = _plain(path, text).split("\n")
    raw = () if _is_python(path) else text.removeprefix("\ufeff").split("\n")
    starts = _python(lines) if _is_python(path) else _script(lines, raw)
    local: dict[int, set[str]] = {}
    loads = _loads(path, text, local) if raw else {}
    ends = [*(n - 1 for n, _ in starts[1:]), len(lines)][: len(starts)]
    found: dict[str, tuple[int, list[Lines], set[str]]] = {}
    for (n, name), end in zip(starts, ends, strict=True):
        if not name and n in loads:
            name = f"import {loads[n][0].path}"
        if not name:
            continue
        while end > n and not lines[end - 1].strip():
            end -= 1
        _, at, words = found.setdefault(name, (n, [], set()))
        at.append((n, end))
        words.update(_NAME.findall("\n".join(lines[n - 1 : end])))
    places: list[tuple[Place, list[Lines]]] = []
    for name, (n, at, words) in found.items():
        told = {one[1:] for one in words if one[0] == _TOLD}
        code = {one for one in words if one[0] != _TOLD}
        names = code | told
        tests = sum(one.startswith("test_") for one in names)
        if tests < 3 or 2 * tests < len(names):
            imports = tuple(link for a, b in at for line in range(a, b + 1) for link in loads.get(line, ())) if loads else ()
            hidden = frozenset(m for a, b in at for line in range(a, b + 1) for m in local.get(line, ())) if local else frozenset[str]()
            one = Place(path, name, n, frozenset(names), frozenset(told - code), imports, hidden)
            places.append((one, at))
    return File(lines, places)


_BRINGS_PYTHON: Final = re.compile(r"^[ \t]*(?:from[ \t]+([.\w]+)[ \t]+import[ \t]*(\([^)]{0,20000}+\)|[^\n]*)|import[ \t]+([^\n]+))", re.M)
_BRINGS_SCRIPT: Final = re.compile(
    r"^(?:import|export)\b([^;\"'`()]{0,20000}+)[\"']([^\"'\n]{1,300})[\"']|\brequire\(\s*[\"'`]([^\"'`\n]{1,300})[\"'`]\s*\)", re.M
)


def module(path: str) -> str:
    *_, folder, file = ("", *path.split("/"))
    stem = file.partition(".")[0]
    return folder if stem in ("__init__", "index") else stem


def brings(path: str, text: str) -> frozenset[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    if _is_python(path):
        for at, some, whole in _BRINGS_PYTHON.findall(text):
            above = path.split("/")[: -max(1, len(at) - len(at.lstrip(".")))]
            of = at.strip(".").rpartition(".")[2] or (above or [""])[-1]
            names = re.findall(r"\w+", re.sub(r"#[^\n]*", "", some))
            found.update((name, of) for name in names)
            found.update((one, "") for one in re.findall(r"\w+", f"{at} {whole}"))
            found.update((b, a) for a, b in re.findall(r"(\w+)\s+as\s+(\w+)", f"{some} {whole}"))
            found.add((of, ""))
        return frozenset(found - {("as", ""), ("", "")} - {("as", of) for _, of in found})
    for some, at, other in _BRINGS_SCRIPT.findall(text):
        at = (at or other).rstrip("/")
        if at.startswith("."):
            at = posixpath.normpath(posixpath.join(posixpath.dirname(path), at))
        of = module(at)
        names = {*re.findall(r"[\w$]+", some)} - {"as", "from", "type", "import"}
        found.update((name, of) for name in names)
        found.add((of, ""))
    return frozenset(found - {("", "")})


def _commit(repo: Path, said: str) -> str:
    asked = ("rev-parse", "--verify", "--quiet", "--end-of-options", said + "^{commit}")
    if found := calm_git.look(repo, *asked, missing=True).decode().strip():
        return found
    raise HarnessError("reach_commit_unknown")


def texts(repo: Path, blobs: Sequence[tuple[str, str]]) -> Iterator[tuple[str, str]]:
    asked = "".join(f"{blob}\n" for _, blob in blobs).encode()
    raw = calm_git.look(repo, "cat-file", "--batch", data=asked) if blobs else b""
    at = 0
    for path, _ in blobs:
        head = raw.index(b"\n", at)
        said = raw[at:head].split()
        # Two words say that it is not here: https://git-scm.com/docs/git-cat-file
        size = int(said[2]) if len(said) == 3 else -1
        if 0 <= size <= LARGEST:
            yield path, raw[head + 1 : head + 1 + size].decode(errors="replace")
        at = head + size + 2


def programs(repo: Path, tip: str, counts: Callable[[str], bool] = is_code) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for row in calm_git.look(repo, "ls-tree", "-r", "-l", "-z", tip).split(b"\0"):
        said, _, name = row.partition(b"\t")
        path = os.fsdecode(name)
        if row and counts(path):
            mode, _, blob, size = said.decode().split()
            if mode.startswith("100") and int(size) <= LARGEST:
                found.append((path, blob))
    return found


class _Change(NamedTuple):
    path: str
    was: str
    old: str
    new: str
    hunks: list[tuple[Lines, Lines]]


def _changes(repo: Path, base: str, tip: str, counts: Callable[[str], bool]) -> list[_Change]:
    plain = ("-r", "-z", "--raw", "--no-abbrev", "-p", "-U0", "-M", "--no-color")
    only = [f":(icase)*.{ending}" for ending in _CODE]
    raw = calm_git.look(repo, "diff-tree", *plain, base, tip, "--", *only)
    head, _, patch = raw.partition(b"\0\0")
    said = iter(head.split(b"\0"))
    files: list[tuple[str, str, str, str, bool]] = []
    for row in said:
        if not row:
            continue
        old_mode, mode, old, new, kind = row.decode().lstrip(":").split()
        name = was = next(said)
        if kind[0] in "RC":
            name = next(said)
        old, new = (blob if m.startswith("100") else "" for m, blob in ((old_mode, old), (mode, new)))
        moved_in = was != name and not counts(os.fsdecode(was))
        one = os.fsdecode(name), os.fsdecode(was), "" if moved_in else old, new, moved_in
        files += [one] * (1 + (kind[0] == "T"))
    found: dict[str, _Change] = {}
    parts = re.split(rb"^diff --git .*$", patch, flags=re.M)[1:]
    for (path, was, old, new, moved_in), part in zip(files, parts, strict=True):
        if not counts(path):
            continue
        one = found.setdefault(path, _Change(path, was, old, new, []))
        if moved_in:
            one.hunks.append(((1, 0), (1, LARGEST)))
            continue
        for hunk in _HUNK.finditer(part):
            a, b, c, d = (int(n) if n is not None else 1 for n in hunk.groups())
            one.hunks.append(((a, a + b - 1), (c, c + d - 1)))
    return list(found.values())


class Sides(NamedTuple):
    was: str
    hunks: list[tuple[Lines, Lines]]


class Changed(NamedTuple):
    places: dict[Key, Place]
    before: dict[Key, Place]
    names: set[str]
    calls: set[str]
    files: dict[str, Sides] = {}


def _meet(some: Iterable[Lines], others: Iterable[Lines]) -> bool:
    others = list(others)
    return any(a <= d and c <= b for a, b in some for c, d in others)


def changed(repo: Path, base: str, tip: str, counts: Callable[[str], bool] = is_code) -> Changed:
    changes = _changes(repo, base, tip, counts)
    sides = [
        dict(texts(repo, [one for one in some if one[1]]))
        for some in (
            [(one.path, one.old) for one in changes],
            [(one.path, one.new) for one in changes],
        )
    ]
    found = Changed({}, {}, set(), set(), {})
    for one in changes:
        old, new = (read(one.path, side.get(one.path, "")) for side in sides)
        found.files[one.path] = Sides(one.was, one.hunks)
        found.before.update({(one.path, place.name): place for place, _ in old.places})
        lines = [after for _, after in one.hunks if after[1] >= after[0]]
        gone = [was for was, after in one.hunks if after[1] < after[0]]
        had = {place.name for place, at in old.places if _meet(gone, at)}
        found.places.update({(one.path, place.name): place for place, at in new.places if place.name in had or _meet(lines, at)})
        fresh = "\n".join(line for a, b in lines for line in new.lines[a - 1 : b])
        was = "\n".join(line for (a, b), _ in one.hunks for line in old.lines[a - 1 : b])
        found.calls.update(word for some in _CALL.findall(fresh) for word in some if word)
        found.names.update(word.removeprefix(_TOLD) for word in _NAME.findall(f"{fresh}\n{was}"))
    return found


class _Names:
    def __init__(self, places: Mapping[Key, Place]) -> None:
        self.places = places
        self.count = Counter(name for one in places.values() for name in one.names)
        self.most = min(max(len(places) // 10, 8), len(places) - 1)
        self.weight = {name: math.log(len(places) / count) for name, count in self.count.items()}
        self.at = defaultdict[str, list[Key]](list)
        for key, one in places.items():
            for name in one.names:
                if self.count[name] <= _USUAL:
                    self.at[name].append(key)

    def rare(self, names: Iterable[str], most: int) -> set[str]:
        most = min(most, self.most)
        return {name for name in names if 1 < self.count[name] <= most}

    def shared(self, names: Iterable[str], power: int = 1) -> dict[Key, float]:
        found = defaultdict[Key, float](float)
        for name in sorted(names):
            for key in self.at[name]:
                found[key] += self.weight[name] ** power
        return found


def _ordered(names: _Names, changed: Sequence[Place], lines: Iterable[str]) -> tuple[list[Key], dict[Key, Place]]:
    own = {(one.path, one.name) for one in changed}
    files = {one.path for one in changed}
    signs: dict[str, dict[Key, float]] = {
        "rare": names.shared(names.rare({n for one in changed for n in one.names}, _RARE)),
        "lines": names.shared(names.rare(lines, _USUAL)),
        "calls": names.shared(names.rare({one.name.rpartition(".")[2] for one in changed}, _CALLED)),
    }
    relative, like = defaultdict[Key, float](float), dict[Key, tuple[float, Place]]()
    for one in changed:
        near = {
            key: much / math.sqrt(len(names.places[key].names) + 30) for key, much in names.shared(names.rare(one.names, _USUAL), 2).items() if key not in own
        }
        closest = sorted(near, key=lambda key: (-near[key], key))[:_RELATIVES]
        for n, key in enumerate(closest):
            relative[key] += 1 / (3 + n)
        for key, much in near.items():
            if key not in like or much > like[key][0]:
                like[key] = much, one
    signs["relative"] = relative
    score = defaultdict[Key, float](float)
    for sign, found in signs.items():
        others = {key: much for key, much in found.items() if key not in own}
        most = max(others.values(), default=0)
        for key, much in others.items():
            score[key] += _WEIGHTS[sign] * much / most
    for key in score:
        score[key] += _SAME_FILE * (key[0] in files)
    order = sorted(score, key=lambda key: (-score[key], key))
    return order, {key: one for key, (_, one) in like.items()}


def _code(one: Place) -> frozenset[str]:
    return one.names - one.told


def _brought(names: _Names, work: Changed) -> list[tuple[str, int]]:
    defined = {key[1].rpartition(".")[2] for key in names.places}
    calls = names.rare(work.calls, _USUAL) & defined
    places = Counter[str]()
    for key, one in work.places.items():
        had = _code(work.before[key]) if key in work.before else frozenset[str]()
        places.update(_code(one) & calls - had - {one.name.rpartition(".")[2]})
    several = [(name, n) for name, n in places.items() if n > 1]
    return sorted(several, key=lambda row: (-row[1], names.count[row[0]], row[0]))


def compare(places: Mapping[Key, Place], work: Changed) -> tuple[list[tuple[str, int]], list[Found]]:
    names = _Names(places)
    new = _brought(names, work)
    order, like = _ordered(names, list(work.places.values()), work.names)
    asked = [name for name, _ in new[:ASKED]]
    shown = {name for one in places.values() for name in _code(one)}

    def found(key: Key) -> Found:
        one, relative = places[key], like.get(key)
        both = one.names & relative.names & shown if relative else frozenset[str]()
        shares = sorted(names.rare(both, _USUAL), key=lambda name: (names.count[name], name))
        return Found(
            *(one.path, one.name, one.line),
            *((relative.name, relative.path) if relative else ("", "")),
            tuple(shares[:4]),
        )

    loaded = {
        key: Found(one.path, one.name, one.line, "", target, ())
        for key, one in places.items()
        if key not in work.places
        for link in one.loads
        for target in link.targets()
        if target in work.files
    }
    return new, [*loaded.values(), *(found(key) for key in order if key not in loaded and key[1] not in asked)]


def why(one: Found) -> str:
    if not one.like and one.like_path:
        return f"loads {screen.name(one.like_path)}."
    if not one.like:
        return "has a name in common with the changed lines."
    said = f"like {screen.name(one.like)}"
    if one.like_path != one.path:
        said += f" in {screen.name(one.like_path)}"
    if one.shares:
        said += ", both have " + ", ".join(map(screen.name, one.shares))
    return said + "."


def between(repo: Path, base: str, tip: str) -> tuple[str, str, int]:
    tip = _commit(repo, tip)
    asked = calm_git.look(repo, "merge-base", _commit(repo, base), tip, missing=True)
    if not asked:
        raise HarnessError("reach_no_common_commit")
    base = asked.decode().strip()
    if base == tip:
        raise HarnessError("reach_nothing_above")
    return base, tip, int(calm_git.look(repo, "rev-list", "--count", tip, "^" + base))


def look(repo: Path, base: str, tip: str) -> Reach:
    base, tip, count = between(repo, base, tip)
    work = changed(repo, base, tip)
    if not work.places:
        return Reach(base, tip, count, [], 0, 0, [], [])
    files = programs(repo, tip)
    places = {(path, one.name): one for path, text in texts(repo, files) for one, _ in read(path, text).places}
    own = list(work.places.values())
    return Reach(base, tip, count, own, len(places), len(files), *compare(places, work))
