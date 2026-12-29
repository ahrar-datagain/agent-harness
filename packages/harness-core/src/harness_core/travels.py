"""Files that run on another machine without the rest of their program: each has to have everything with it that it imports.

`[travels]` in `.harness.toml` names the groups, and `[travels.stays]` what a file needs only at home, or finds there in another way."""

import ast
import sys
import tomllib
from collections.abc import Iterator, Set
from contextlib import suppress
from pathlib import Path
from typing import Final, NamedTuple, cast

SETTINGS: Final = ".harness.toml"


class Gap(NamedTuple):
    path: str
    line: int
    says: str


class _Import(NamedTuple):
    line: int
    name: str
    file: str
    late: bool


def gaps(root: Path, changed: Set[str]) -> Iterator[Gap]:
    """What these files of a checkout lack in each group that they belong to, and what all of a group lack if its list has changed. A name
    without a file is said each time, because the list is wrong for everybody then."""
    try:
        text = (root / SETTINGS).read_text()
        said = tomllib.loads(text).get("travels", {})
    except OSError, ValueError:
        return
    stays = said.pop("stays", {})
    found: dict[tuple[str, _Import], list[str]] = {}
    for group, names in cast(dict[str, list[str]], said).items():
        line = next((n for n, row in enumerate(text.splitlines(), 1) if row.startswith(group)), 1)  # fmt: skip
        named = {name: _files(root, name) for name in names}
        if unread := [name for name, files in named.items() if not files]:
            yield Gap(SETTINGS, line, f"`{group}` names `{', '.join(unread)}`, and that is no list of plain names that can be read there.")  # fmt: skip
            continue
        files = {file for of in named.values() for file in of}
        if gone := sorted(file for file in files if not (root / file).is_file()):
            yield Gap(SETTINGS, line, f"`{group}` names {', '.join(gone)}, and nothing lies there.")  # fmt: skip
            continue
        lists = {SETTINGS, *(name.partition(":")[0] for name in names if ":" in name)}
        for file in sorted(files if changed & lists else files & changed):
            for one in _imports(root, file):
                word = f"{Path(file).name}: {one.name}" in stays
                if one.file not in files and not (word and (one.late or not one.file)):
                    found.setdefault((file, one), []).append(f"`{group}`")
    for (file, one), groups in found.items():
        yield Gap(file, one.line, f"This file also runs on another machine without the rest ({', '.join(groups)}), and `{one.name}` isn't with it there.")  # fmt: skip


def _parsed(path: Path) -> ast.Module:
    """What is no Python has no imports here. The check of the form says that it is broken."""
    try:
        return ast.parse(path.read_text())
    except OSError, SyntaxError:
        return ast.Module([], [])


def _files(root: Path, name: str) -> list[str]:
    """`FILE`, or `FILE:NAME` for all that this list in it names. They lie in the same folder. Nothing if only the program could say it."""
    file, _, wanted = name.partition(":")
    for node in _parsed(root / file).body if wanted else ():
        if isinstance(node, ast.AnnAssign | ast.Assign) and node.value:
            to = node.target if isinstance(node, ast.AnnAssign) else node.targets[0]
            if ast.unparse(to) == wanted:
                with suppress(ValueError):
                    return [(Path(file).parent / f"{one}.py").as_posix() for one in ast.literal_eval(node.value)]  # fmt: skip
    return [] if wanted else [file]


def _imports(root: Path, file: str) -> Iterator[_Import]:
    """Each import that isn't Python's own, with its file here if it has one, and whether it only comes when a function is called."""
    top = (root / file).parent
    while (top / "__init__.py").exists():
        top = top.parent

    def lies(module: str) -> str:
        at = top / module.replace(".", "/")
        both = at.with_name(f"{at.name}.py"), at / "__init__.py"
        return next((one.relative_to(root).as_posix() for one in both if one.is_file()), "")  # fmt: skip

    todo: list[tuple[ast.AST, bool]] = [(_parsed(root / file), False)]
    while todo:
        node, late = todo.pop()
        if isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING":
            todo += [(one, late) for one in node.orelse]
            continue
        late = late or isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        todo += [(one, late) for one in ast.iter_child_nodes(node)]
        if isinstance(node, ast.ImportFrom) and node.level:
            yield _Import(node.lineno, ast.unparse(node), "", late)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            base = node.module or "" if isinstance(node, ast.ImportFrom) else ""
            for module in sorted({one.name if not base else whole if lies(whole := f"{base}.{one.name}") else base for one in node.names}):  # fmt: skip
                if module.partition(".")[0] not in sys.stdlib_module_names:
                    yield _Import(node.lineno, module.rpartition(".")[2], lies(module), late)  # fmt: skip
