from __future__ import annotations

import json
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


parse_script = _parse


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


type _Span = tuple[int, int]
type _Imports = dict[_Span, tuple[str, set[str]]]


class _Script(NamedTuple):
    imports: _Imports
    declared: set[str]


def _static_imports(path: str, text: str) -> _Script | None:
    root = _parse(path, text)
    if not root or root.find(any=[{"kind": "import"}, {"kind": "meta_property"}]) or re.search(r"\b(?:require|eval|module|exports)\b", text):
        return None
    found: _Imports = {}
    declared: set[str] = set()
    bindings: set[str] = set()
    namespaces: dict[str, set[str]] = {}
    for node in root.named_children():
        source = node.field("source")
        if node.kind() != "import_statement":
            if source:
                return None
            if (
                node.kind() == "export_statement"
                and (declaration := node.field("declaration"))
                and declaration.kind() in ("type_alias_declaration", "interface_declaration", "class_declaration", "enum_declaration")
                and (name := declaration.field("name"))
            ):
                declared.add("default" if any(token.kind() == "default" for token in node.children()) else name.text())
            continue
        if not source or source.kind() != "string":
            return None
        span = node.range().start.index, source.range().end.index
        spec = source.text()[1:-1]
        names: set[str] = set()
        found[span] = spec, names
        parts = [c.kind() for c in node.children() if c.kind() not in ("comment", ";")]
        if parts != ["import", "type", "import_clause", "from", "string"]:
            continue
        clause = next(c for c in node.children() if c.kind() == "import_clause")
        forms = clause.named_children()
        if len(forms) != 1:
            return None
        form = forms[0]
        if form.kind() in ("identifier", "namespace_import"):
            local = form.text() if form.kind() == "identifier" else form.named_children()[-1].text()
            if local in bindings:
                return None
            bindings.add(local)
            if form.kind() == "identifier":
                names.add("default")
            else:
                namespaces[local] = names
            continue
        if form.kind() != "named_imports":
            return None
        for item in form.find_all(kind="import_specifier"):
            name = item.field("name")
            if not name or item.children()[0].kind() != "identifier":
                return None
            local = (item.field("alias") or name).text()
            if local in bindings:
                return None
            bindings.add(local)
            names.add(name.text())
    if bindings:
        for use in root.find_all(any=[{"kind": "identifier"}, {"kind": "shorthand_property_identifier"}]):
            if use.text() not in bindings or not (parent := use.parent()) or parent.kind() in ("import_clause", "namespace_import", "import_specifier"):
                continue
            if parent.kind() != "nested_type_identifier" or use.text() not in namespaces or not (field := parent.field("name")):
                return None
            namespaces[use.text()].add(field.text())
    return _Script(found, declared)


def _same_sources(repo: Path, base: str, tree_sha: str | None, wanted: set[str], changed: set[str], sources: Mapping[str, str]) -> bool:
    from harness_core.copies_pieces import number

    if tree_sha is not None:
        if not OID.fullmatch(tree_sha) or receipts.git_tree_sha_for_commit(repo, tree_sha) != tree_sha:
            return False
        diff = calm_git.look(repo, "diff-tree", "-r", "-z", "--no-renames", "--name-only", base, tree_sha, "--")
        if set(diff.split(b"\0")) != {b"", *map(os.fsencode, changed)}:
            return False
    blobs = dict(reach.programs(repo, tree_sha or base, wanted.__contains__))
    if blobs.keys() != wanted:
        return False
    paths = sorted(wanted & changed)
    data = os.fsencode("".join(json.dumps(path, ensure_ascii=False) + "\n" for path in paths))
    live = calm_git.look(repo, "hash-object", "--no-filters", "--stdin-paths", data=data).decode("ascii").splitlines()
    for path, oid in zip(paths, live, strict=True):
        if tree_sha and blobs[path] != oid:
            return False
        blobs[path] = oid
    return all(number(sources[path].encode(), len(base) == 64) == oid for path, oid in blobs.items())


def remove_type_imports(
    repo: Path,
    tree_sha: str | None,
    changed: Sequence[str],
    sources: Mapping[str, str],
    pages: Collection[str],
    graph: dict[str, set[str]],
    occurrences: Mapping[str, Mapping[_Span, str]],
    extensions: Sequence[str],
) -> None:
    imports = cache(_static_imports)
    targets = set(changed) & graph.keys() & sources.keys()

    @cache
    def checked(rel: str) -> set[str] | None:
        script = imports(posixpath.basename(rel), sources[rel])
        edges = occurrences.get(rel, {})
        if script is None or script.imports.keys() != edges.keys():
            return None
        erased: set[str] = set()
        runtime: set[str] = set()
        for span, target in edges.items():
            spec, names = script.imports[span]
            stem, ext = posixpath.splitext(target)
            if (
                target not in sources
                or not spec.startswith(("./", "../"))
                or posixpath.normpath(posixpath.join(posixpath.dirname(rel), spec)) not in (target, stem)
            ):
                return None
            if any((stem + e != target and stem + e in sources) or stem + "/index" + e in sources for e in extensions):
                return None
            if (
                names
                and target in targets
                and ext in (".ts", ".tsx")
                and (dependency := imports(posixpath.basename(target), sources[target]))
                and names <= dependency.declared
            ):
                erased.add(target)
            else:
                runtime.add(target)
        return erased - runtime

    try:
        possible = {
            rel: erased
            for rel, edges in occurrences.items()
            if rel.endswith((".ts", ".tsx")) and "type" in sources[rel] and not targets.isdisjoint(edges.values()) and (erased := checked(rel))
        }
        if not possible:
            return
        with within(10):
            base = receipts.git_tree_sha_for_commit(repo)
            dirty = parity.dirty_entries(repo)
            if not base or {name for name, code in dirty if code in (" M", "M ")} != set(changed) or len(dirty) != len(changed):
                return
            parents = {parent for page in pages for parent in Path(page).parents if "app" in parent.parts}
            inputs, blocked = _render_inputs(repo, base, sources, parents)
            if not inputs.issubset(sources):
                return
            for entry in inputs - possible.keys():
                if not _plain_shell(entry, sources[entry]):
                    blocked.add(Path(entry).parent)

            shared = {rel for rel in possible if rel in graph or rel not in pages}
            pending = list(possible)
            if shared:
                pending.extend(pages)
            checked_sources: set[str] = set()
            while pending:
                rel = pending.pop()
                if rel in checked_sources:
                    continue
                checked_sources.add(rel)
                if checked(rel) is None:
                    return
                pending.extend(occurrences.get(rel, {}).values())
            if shared and blocked:
                return
            if not _same_sources(repo, base, tree_sha, checked_sources | inputs, set(changed), sources):
                return
            if parity.dirty_entries(repo) != dirty or receipts.git_tree_sha_for_commit(repo) != base:
                return
    except HarnessError, OSError, ValueError, IndexError, ImportError:
        return
    for rel, erased in possible.items():
        if blocked.isdisjoint(Path(rel).parents):
            for target in erased:
                graph[target].discard(rel)


def _module_literal(value: SgNode) -> bool:
    if value.kind() == "number":
        return bool(re.fullmatch(r"0|[1-9][0-9]*", value.text()))
    return value.kind() in ("string", "true", "false", "null")


def _shape(node: SgNode) -> tuple[str, ...]:
    return tuple(child.kind() for child in node.children() if child.kind() != ";")


def _constant_except_value(path: str, text: str) -> tuple[str, str, str] | None:
    root = _parse(path, text)
    if not root or _shape(root) != ("export_statement",):
        return None
    export = root.children()[0]
    if _shape(export) != ("export", "lexical_declaration"):
        return None
    declaration = export.children()[1]
    if _shape(declaration) != ("const", "variable_declarator"):
        return None
    binding = declaration.children()[1]
    match binding.children():
        case [name, equals, value] if name.kind() == "identifier" and equals.kind() == "=" and _module_literal(value):
            span = value.range()
            return name.text(), text[: span.start.index], text[span.end.index :]
        case _:
            return None


class _Consumer(NamedTuple):
    source: str
    imported: str
    fixed: frozenset[str]


def _consumer(path: str, text: str, page: bool) -> _Consumer | None:
    root = _parse(path, text)
    if not root:
        return None
    match root.named_children():
        case [load, *functions] if load.kind() == "import_statement" and functions:
            pass
        case _:
            return None
    if _shape(load) != ("import", "import_clause", "from", "string"):
        return None
    clause, source = load.named_children()
    if _shape(clause) != ("named_imports",):
        return None
    items = clause.children()[0]
    if _shape(items) != ("{", "import_specifier", "}") or _shape(items.children()[1]) != ("identifier",):
        return None
    imported = items.children()[1].text()
    spec = source.text()[1:-1]
    if not spec.startswith(("./", "../")) or re.search(r"[?#%]", spec) or (page and len(functions) != 1):
        return None
    seen = {"then", "__esModule", "arguments", "eval"}
    if imported in seen:
        return None
    seen.add(imported)
    fixed: set[str] = set()
    used = False
    expected = ("export", "default", "function_declaration") if page else ("export", "function_declaration")
    for export in functions:
        if _shape(export) != expected:
            return None
        fn = export.named_children()[0]
        if _shape(fn) != ("function", "identifier", "formal_parameters", "statement_block"):
            return None
        name, params, body = fn.named_children()
        if name.text() in seen or params.named_children() or _shape(body) != ("{", "return_statement", "}"):
            return None
        seen.add(name.text())
        match body.named_children()[0].named_children():
            case [value]:
                pass
            case _:
                return None
        if page:
            if value.kind() != "call_expression" or _shape(value) != ("identifier", "arguments"):
                return None
            callee, args = value.named_children()
            if callee.text() != imported or args.named_children():
                return None
        elif _module_literal(value):
            fixed.add(name.text())
        elif value.kind() == "identifier" and value.text() == imported:
            used = True
        else:
            return None
    if not page and not (used and fixed):
        return None
    return _Consumer(spec, imported, frozenset(fixed))


def remove_fixed_calls(
    repo: Path,
    base: Baseline,
    tree_sha: str | None,
    path: str,
    sources: Mapping[str, str],
    pages: Collection[str],
    graph: dict[str, set[str]],
    extensions: Sequence[str],
) -> None:
    if path not in sources or not re.match(r"\s*export\s+const\b", sources[path]):
        return

    def unambiguous(target: str) -> bool:
        stem = posixpath.splitext(target)[0]
        return not any((stem + e != target and stem + e in sources) or stem + "/index" + e in sources for e in extensions)

    def direct(caller: str, spec: str, target: str) -> bool:
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(caller), spec))
        return resolved in (posixpath.splitext(target)[0], target) and unambiguous(target)

    try:
        current = _constant_except_value(path, sources[path])
        if not current:
            return
        parse = cache(_consumer)
        fixed: list[tuple[str, str]] = []
        for helper in graph[path]:
            if helper not in graph or helper in pages:
                continue
            module = parse(posixpath.basename(helper), sources[helper], False)
            if not module or module.imported != current[0] or not direct(helper, module.source, path):
                continue
            for page in graph[helper]:
                if page not in pages or page in graph or "[" in page or "(" in page or not unambiguous(page):
                    continue
                caller = parse(posixpath.basename(page), sources[page], True)
                if caller and caller.imported in module.fixed and direct(page, caller.source, helper):
                    fixed.append((helper, page))
        if not fixed:
            return
        with within(10):
            originals = reach.programs(repo, base.tree, {path}.__contains__)
            original = dict(reach.texts(repo, originals)).get(path)
            if not original or original == sources[path] or _constant_except_value(path, original) != current:
                return
            parents = {parent for _, page in fixed for parent in Path(page).parents}
            inputs, blocked = _render_inputs(repo, base.tree, sources, parents)
            if path in inputs or not inputs.issubset(sources):
                return
            for entry in inputs:
                if not _plain_shell(entry, sources[entry]):
                    blocked.add(Path(entry).parent)
            wanted = {name for edge in fixed for name in edge} | inputs | {path}
            if not _same_sources(repo, base.tree, tree_sha, wanted, {path}, sources) or baseline(repo, path) != base:
                return
    except HarnessError, OSError, ValueError, IndexError, ImportError:
        return
    for helper, page in fixed:
        if helper not in inputs and blocked.isdisjoint(Path(page).parents):
            graph[helper].discard(page)
