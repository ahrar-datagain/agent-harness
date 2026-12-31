from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Collection, Mapping, Sequence
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from harness_core import calm_git, parity, reach, receipts
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, within

if TYPE_CHECKING:
    from ast_grep_py import SgNode


def _parse(path: str, text: str) -> SgNode | None:
    from ast_grep_py import SgRoot

    if "\ufffd" in text or "\\" in text or "\0" in text:
        return None
    language = {".tsx": "tsx", ".ts": "typescript"}.get(Path(path).suffix, "javascript")
    root = SgRoot(text, language).root()
    pending = [root]
    while pending:
        node = pending.pop()
        span = node.range()
        if node.kind() == "ERROR" or span.start.index == span.end.index:
            return None
        pending.extend(node.children())
    return root


def _simple_return(function: SgNode) -> bool:
    params = function.field("parameters")
    body = function.field("body")
    if not params or not body:
        return False
    arguments: set[str] = set()
    for parameter in params.named_children():
        if not re.fullmatch(r"[a-zA-Z_$][\w$]*(?:\s*:\s*(?:number|string|boolean))?", parameter.text()):
            return False
        argument = parameter.text().partition(":")[0].strip()
        if argument in arguments:
            return False
        arguments.add(argument)
    statements = body.named_children()
    if len(statements) != 1 or statements[0].kind() != "return_statement":
        return False
    values = statements[0].named_children()
    if not values:
        return False
    while values:
        value = values.pop()
        if value.kind() in ("binary_expression", "parenthesized_expression", "ternary_expression"):
            values.extend(value.named_children())
        elif value.kind() == "identifier" and value.text() in arguments:
            continue
        elif value.kind() not in ("number", "string", "true", "false", "null"):
            return False
    return True


def _functions(path: str, text: str) -> dict[str, str]:
    root = _parse(path, text)
    if not root:
        return {}
    functions: dict[str, str] = {}
    for statement in root.named_children():
        if statement.kind() == "empty_statement":
            continue
        declaration = statement.field("declaration")
        if not declaration or declaration.kind() != "function_declaration" or not re.match(r"export\s+function\s+", statement.text()):
            return {}
        name = declaration.field("name")
        if not name or name.text() in functions or name.text() in ("then", "__esModule") or not _simple_return(declaration):
            return {}
        functions[name.text()] = statement.text()
    return functions


def _previous_names(path: str, before: str, now: str) -> set[str]:
    if not before or not now.startswith(before) or before == now:
        return set()
    old = _functions(path, before)
    new = _functions(path, now)
    added = new.keys() - old.keys()
    if not old or not added or not old.items() <= new.items() or not added.isdisjoint(re.findall(r"[\w$]+", before)):
        return set()
    return set(old)


def _named_import(page: str, text: str, names: set[str]) -> str:
    root = _parse(page, text)
    if not root:
        return ""
    match root.named_children():
        case [statement, shown] if statement.kind() == "import_statement" and shown.kind() == "export_statement":
            pass
        case _:
            return ""
    source = statement.field("source")
    if not source or not re.match(r"import\s*\{", statement.text()) or not re.match(r"export\s+default\b", shown.text()):
        return ""
    if re.search(r"\b(?:import|require|eval|module|exports)\b|\.\.\.", shown.text()):
        return ""
    bindings: set[str] = set()
    for item in statement.find_all(kind="import_specifier"):
        name = item.field("name")
        if not name or name.text() not in names or item.children()[0].kind() != "identifier":
            return ""
        binding = (item.field("alias") or name).text()
        if binding in bindings:
            return ""
        bindings.add(binding)
    return source.text()[1:-1] if bindings else ""


class Baseline(NamedTuple):
    tree: str
    staged: bool
    inode: int
    changed_ns: int


def baseline(repo: Path, path: str) -> Baseline | None:
    try:
        with within(5):
            tree = receipts.git_tree_sha_for_commit(repo)
            dirty = parity.dirty_entries(repo)
            if tree and dirty in ([(path, " M")], [(path, "M ")]):
                info = (repo / path).lstat()
                return Baseline(tree, dirty[0][1] == "M ", info.st_ino, info.st_ctime_ns)
    except HarnessError, OSError, ValueError:
        return None
    return None


_RENDER = frozenset("layout template loading error default not-found global-error global-not-found forbidden unauthorized head".split())


def _render_inputs(repo: Path, tree: str, sources: Mapping[str, str], parents: set[Path]) -> tuple[set[str], set[Path]]:
    tracked = calm_git.look(repo, "ls-tree", "-rz", "--name-only", tree)
    names = set(sources)
    names.update(os.fsdecode(name) for name in tracked.split(b"\0") if name)
    inputs: set[str] = set()
    blocked: set[Path] = set()
    for name in names:
        folder, _, file = name.rpartition("/")
        if "/@" in folder:
            blocked.add(Path(folder.partition("/@")[0]))
        elif file.partition(".")[0] in _RENDER and Path(folder) in parents:
            inputs.add(name)
    return inputs, blocked


def _plain_shell(path: str, text: str) -> bool:
    if not re.match(r"\s*export\s+default\s+function\b", text) or re.search(r"\b(?:import|require|module|exports|eval)\b|\.\.\.", text):
        return False
    root = _parse(path, text)
    if not root or len(root.named_children()) != 1:
        return False
    declaration = root.named_children()[0].field("declaration")
    body = declaration.field("body") if declaration else None
    if not body or len(body.named_children()) != 1 or body.named_children()[0].kind() != "return_statement":
        return False
    if root.find(any=[{"kind": "call_expression"}, {"kind": "new_expression"}, {"kind": "await_expression"}]):
        return False
    values = body.named_children()[0].named_children()
    if not values:
        return False
    while values:
        value = values.pop()
        if value.kind() == "identifier":
            parent = value.parent()
            tag = parent and parent.kind() in ("jsx_opening_element", "jsx_closing_element", "jsx_self_closing_element")
            if value.text() != "children" and not (tag and re.fullmatch(r"[a-z][a-z0-9]*", value.text())):
                return False
        elif value.kind() in ("string", "property_identifier", "jsx_text"):
            continue
        elif value.kind() in (
            "jsx_element",
            "jsx_opening_element",
            "jsx_closing_element",
            "jsx_self_closing_element",
            "jsx_expression",
            "jsx_attribute",
            "parenthesized_expression",
        ):
            values.extend(value.named_children())
        else:
            return False
    return True


def independent_pages(
    repo: Path,
    base: Baseline,
    tree_sha: str | None,
    path: str,
    sources: Mapping[str, str],
    pages: Collection[str],
    graph: Mapping[str, set[str]],
    extensions: Sequence[str],
) -> set[str]:
    candidates = {page for page in graph.get(path, ()) if page in pages and page not in graph}
    stem = posixpath.splitext(path)[0]
    if not candidates or path not in sources:
        return set()
    if any((stem + ext != path and stem + ext in sources) or stem + "/index" + ext in sources for ext in extensions):
        return set()
    try:
        with within(10):
            parents = {parent for page in candidates for parent in Path(page).parents if "app" in parent.parts}
            inputs, blocked = _render_inputs(repo, base.tree, sources, parents)
            if path in inputs or not inputs.issubset(sources):
                return set()
            wanted = candidates | inputs | {path}
            blobs = dict(reach.programs(repo, base.tree, wanted.__contains__))
            if blobs.keys() != wanted:
                return set()
            unique = set(blobs.values())
            old = dict(reach.texts(repo, [(oid, oid) for oid in unique]))
            if old.keys() != unique:
                return set()
            now = sources[path]
            names = _previous_names(path, old[blobs[path]], now)
            if not names:
                return set()
            if tree_sha is not None:
                if not OID.fullmatch(tree_sha) or receipts.git_tree_sha_for_commit(repo, tree_sha) != tree_sha:
                    return set()
                changed = calm_git.look(repo, "diff-tree", "-r", "-z", "--no-renames", "--name-only", base.tree, tree_sha, "--")
                if changed != os.fsencode(path) + b"\0" or calm_git.look(repo, "cat-file", "blob", f"{tree_sha}:{path}") != now.encode():
                    return set()

            @cache
            def imported(suffix: str, blob: str) -> str:
                return _named_import("page" + suffix, old[blob], names)

            for entry in inputs:
                if sources[entry] != old[blobs[entry]] or not _plain_shell(entry, sources[entry]):
                    blocked.add(Path(entry).parent)

            safe: set[str] = set()
            for page in candidates:
                if not blocked.isdisjoint(Path(page).parents):
                    continue
                blob = blobs[page]
                if sources[page] != old[blob]:
                    return set()
                specifier = imported(posixpath.splitext(page)[1], blob)
                if specifier.startswith(("./", "../")) and posixpath.normpath(posixpath.join(posixpath.dirname(page), specifier)) in (path, stem):
                    safe.add(page)
            file = repo / path
            if safe and file.resolve() == file and file.read_bytes() == now.encode() and baseline(repo, path) == base:
                return safe
    except HarnessError, OSError, ValueError, IndexError, ImportError:
        return set()
    return set()
