"""Files that run on another machine without the rest of their program: each has to have everything with it that it imports.

`[travels]` in `.harness.toml` names the groups, and `[travels.stays]` what a file needs only at home, or finds there in another way."""

import ast
import sys
import tomllib
from collections.abc import Iterator, Set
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
    stays = cast(dict[str, str], said.pop("stays", {}))
    known: dict[str, list[_Import]] = {}
    found: dict[tuple[str, _Import], list[str]] = {}
    for group, names in cast(dict[str, list[str]], said).items():
        lists = {SETTINGS, *(name.partition(":")[0] for name in names if ":" in name)}
        files = {file for name in names for file in _files(root, name)}
        if gone := sorted(file for file in files | lists if not (root / file).is_file()):  # fmt: skip
            line = next(n for n, one in enumerate(text.splitlines(), 1) if one.startswith(f"{group} ="))  # fmt: skip
            yield Gap(SETTINGS, line, f"`{group}` names {', '.join(gone)}, and nothing lies there.")  # fmt: skip
            continue
        for file in sorted(files if changed & lists else files & changed):
            if file not in known:
                known[file] = [*_imports(root, file)]
            for one in known[file]:
                word = stays.get(f"{Path(file).name}: {one.name}")
                if one.file not in files and not (word and (one.late or not one.file)):
                    found.setdefault((file, one), []).append(f"`{group}`")
    for (file, one), groups in found.items():
        yield Gap(file, one.line, f"This file also runs on another machine without the rest ({', '.join(groups)}), and `{one.name}` isn't with it there.")  # fmt: skip


def _parsed(path: Path) -> ast.Module:
    """What is no Python has no imports here. The check of the form says that it is broken."""
    try:
        return ast.parse(path.read_text())
    except SyntaxError:
        return ast.Module([], [])


def _files(root: Path, name: str) -> Iterator[str]:
    """`FILE`, or `FILE:NAME` for all that this list in it names. They lie in the same folder."""
    file, _, wanted = name.partition(":")
    if not wanted:
        yield file
        return
    if not (root / file).is_file():
        return
    for node in _parsed(root / file).body:
        if isinstance(node, ast.AnnAssign | ast.Assign) and isinstance(node.value, ast.Tuple):  # fmt: skip
            to = node.target if isinstance(node, ast.AnnAssign) else node.targets[0]
            if isinstance(to, ast.Name) and to.id == wanted:
                yield from (f"{Path(file).parent.as_posix()}/{one.value}.py" for one in node.value.elts if isinstance(one, ast.Constant))  # fmt: skip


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
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
            todo += [(one, late) for one in node.orelse]
            continue
        late = late or isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda)  # fmt: skip
        todo += [(one, late) for one in ast.iter_child_nodes(node)]
        if isinstance(node, ast.Import):
            asked = {one.name for one in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = ".".join([*(root / file).parents[node.level - 1].relative_to(top).parts, *filter(None, [base])])  # fmt: skip
            asked = {whole if lies(whole := f"{base}.{one.name}") else base for one in node.names}  # fmt: skip
        else:
            continue
        for module in sorted(asked):
            if module.partition(".")[0] not in sys.stdlib_module_names:
                yield _Import(node.lineno, module.rpartition(".")[2], lies(module), late)  # fmt: skip
