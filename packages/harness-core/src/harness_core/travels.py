"""Files that run on another machine without the rest of their program: each has to have everything with it that it imports.

`[travels]` in `.harness.toml` names the groups, and `[travels.stays]` what a file needs only at home, or finds there in another way."""

import ast
import re
import sys
import tomllib
from collections.abc import Iterator, Set
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import radar, workspace_policy
from harness_core.errors import HarnessError

SETTINGS: Final = ".harness.toml"
_ADD: Final = f"Add it to the list that [travels] in {SETTINGS} names. If this line never runs there, it goes into the function that needs it, and why into [travels.stays]."
_RIGHT: Final = "Put this line right. Until then nobody sees what is missing there."


class Gap(NamedTuple):
    path: str
    line: int
    says: str
    fix: str


class _Import(NamedTuple):
    line: int
    name: str
    file: Path | None
    late: bool


class _Unread(Exception):
    """A list that nobody can read without running the program."""


def gaps(root: Path, changed: Set[str]) -> Iterator[Gap]:
    """What these files of a checkout lack in each group that they belong to, and what all of a group lack if its list has changed. What is
    wrong with the settings is said each time, because it is wrong for everybody then."""
    settings, inside = _settings(root)
    try:
        text = settings.read_text()
        said: Any = tomllib.loads(text).get("travels", {})
    except OSError, ValueError:
        return

    def place(name: str) -> Path:
        ours = name.startswith(inside)
        return root / name.removeprefix(inside) if ours else settings.parent / name

    def shown(file: Path) -> str:
        return file.relative_to(root, walk_up=True).as_posix()

    def wrong(key: str, says: str) -> Gap:
        rows = [*enumerate(text.splitlines(), 1)]
        table = next((n for n, row in rows if re.match(r"\s*\[\s*travels\b", row)), 1)
        own = rf"""\s*(\[\s*travels\s*\.\s*)?["']?{re.escape(key)}["']?\s*[]=]"""
        line = next((n for n, row in rows if n >= table and re.match(own, row)), table)
        return Gap(shown(settings), line, says, _RIGHT)

    if not isinstance(said, dict):
        yield wrong("travels", "`travels` has to be a table, `[travels]`.")
        return
    groups = cast(dict[str, Any], said)
    stays = groups.pop("stays", {})
    if not isinstance(stays, dict) or not all(isinstance(why, str) and why for why in cast(dict[str, object], stays).values()):  # fmt: skip
        yield wrong("stays", '`[travels.stays]` has one line for each reason: "file.py: name" = "why".')  # fmt: skip
        return
    known: dict[Path, list[_Import]] = {}
    found: dict[tuple[Path, _Import], list[str]] = {}
    touched = {root / name for name in changed}
    for group, names in groups.items():
        if not isinstance(names, list) or not all(isinstance(name, str) for name in cast(list[object], names)):  # fmt: skip
            yield wrong(group, f"`{group}` has to be a list of files, each `FILE` or `FILE:NAME`.")  # fmt: skip
            continue
        asked = [(place(file), wanted) for file, _, wanted in (name.partition(":") for name in cast(list[str], names))]  # fmt: skip
        try:
            files = {one for file, wanted in asked for one in (_listed(file, wanted) if wanted else [file])}  # fmt: skip
        except _Unread as exc:
            yield wrong(group, f"`{group}` names `{exc}`, and there is no list of names that can be read without running the program.")  # fmt: skip
            continue
        if gone := sorted(shown(file) for file in files if not file.is_file()):
            yield wrong(group, f"`{group}` names {', '.join(gone)}, and nothing lies there.")  # fmt: skip
            continue
        lists = {settings, *(file for file, wanted in asked if wanted)}
        for file in sorted(files if touched & lists else files & touched):
            if file not in known:
                known[file] = [*_imports(file)]
            for one in known[file]:
                word = f"{file.name}: {one.name}" in stays
                if one.file not in files and not (word and (one.late or not one.file)):
                    found.setdefault((file, one), []).append(f"`{group}`")
    for (file, one), where in found.items():
        yield Gap(shown(file), one.line, f"This file also runs on another machine without the rest ({', '.join(where)}), and `{one.name}` isn't with it there.", _ADD)  # fmt: skip


def _settings(root: Path) -> tuple[Path, str]:
    """The settings of this checkout, as they are in it. Several repositories in one folder share the file that lies above them, and there the
    name of each file begins with that of its repository. The commands that check such a file say what is wrong with it."""
    own = root / SETTINGS
    if not own.is_file():
        try:
            above = workspace_policy.discover_policy(root)
        except HarnessError:
            above = None
        main = radar.canonical_workspace(root)
        if above and above.parent in main.parents:
            return above, f"{main.relative_to(above.parent).as_posix()}/"
    return own, ""


@lru_cache(maxsize=4)
def _parsed(text: str) -> ast.Module:
    """What is no Python has no imports here. The check of the form says that it is broken."""
    try:
        return ast.parse(text)
    except SyntaxError:
        return ast.Module([], [])


def _listed(file: Path, wanted: str, before: int = sys.maxsize) -> Iterator[Path]:
    """The files that this list of a program names. They lie beside it. `*NAME` and `*module.NAME` bring what another list names."""
    said: ast.stmt | None = None
    for node in _parsed(file.read_text()).body if file.is_file() else ():
        if isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign) and node.lineno < before:  # fmt: skip
            to = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(one, ast.Name) and one.id == wanted for one in to):
                said = node
    if not isinstance(said, ast.Assign | ast.AnnAssign) or not isinstance(said.value, ast.Tuple | ast.List):  # fmt: skip
        raise _Unread(f"{file.name}:{wanted}")
    for one in said.value.elts:
        match one:
            case ast.Constant(str(name)):
                yield file.parent / f"{name}.py"
            case ast.Starred(ast.Name(name)):
                yield from _listed(file, name, said.lineno)
            case ast.Starred(ast.Attribute(ast.Name(module), name)):
                yield from _listed(file.with_name(f"{module}.py"), name)
            case _:
                raise _Unread(f"{file.name}:{wanted}")


def _imports(file: Path) -> Iterator[_Import]:
    """Each import that isn't Python's own, with its file here if it has one, and whether it only comes when a function is called."""
    top = file.parent
    while (top / "__init__.py").exists():
        top = top.parent

    def lies(base: Path, module: str) -> Path | None:
        at = base.joinpath(*filter(None, module.split(".")))
        both = at / "__init__.py", at.with_name(f"{at.name}.py")
        return next((one for one in both if one.is_file()), None)

    todo: list[tuple[ast.AST, bool]] = [(_parsed(file.read_text()), False)]
    while todo:
        node, late = todo.pop()
        match node:
            case ast.If(ast.Name("TYPE_CHECKING") | ast.Attribute(attr="TYPE_CHECKING")):  # fmt: skip
                todo += [(one, late) for one in node.orelse]
                continue
            case ast.Import():
                base, asked = top, {one.name for one in node.names}
            case ast.ImportFrom():
                base = file.parents[node.level - 1] if node.level else top
                module = node.module or ""
                asked = {whole if lies(base, whole := f"{module}.{one.name}") or not module else module for one in node.names}  # fmt: skip
            case _:
                late = late or isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
                todo += [(one, late) for one in ast.iter_child_nodes(node)]
                continue
        for one in sorted(asked):
            there, words = lies(base, one), one.strip(".").split(".")
            if base != top or there or words[0] not in sys.stdlib_module_names:
                yield _Import(node.lineno, words[-1 if there or base != top else 0], there, late)  # fmt: skip
