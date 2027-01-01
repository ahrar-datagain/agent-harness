from __future__ import annotations

import hashlib
import heapq
import os
import re
import stat
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from harness_core import calm_git, parity, radar, reach, receipts, routes, ui_config_walk, ui_exports
from harness_core.leak.repository import within

if TYPE_CHECKING:
    from ast_grep_py import SgNode


_CONFIG = re.compile(r"next\.config\.[cm]?[jt]s")
_CODE = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
_READ = re.compile(r"(?:[\w$]+\.)?(?:readFileSync|readFile)$")
_PATH_METHODS = ("join", "resolve", "basename")
_LIST = "readdirSync"
_HASH = "createHash"
_FILE = "readFileSync"
_FS_METHODS = (_LIST, _FILE, "lstatSync", "existsSync")
_NAME_ORDER = re.compile(r"\(\s*([a-zA-Z_$][\w$]*)\s*,\s*([a-zA-Z_$][\w$]*)\s*\)\s*=>\s*\1\.name\.localeCompare\(\s*\2\.name\s*\)")


def _identity(path: Path) -> tuple[int, int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_ctime_ns


def _optional_file(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.name != path.name.rstrip():
        raise ValueError("Expected a regular file with one link")
    return info.st_dev, info.st_ino, info.st_ctime_ns


def _module_scope(node: SgNode) -> bool:
    scopes = ("statement_block", "arrow_function", "formal_parameters", "class_body", "catch_clause", "for_statement", "for_in_statement", "switch_body")
    return not any(p.kind() in scopes for p in node.ancestors())


def _changes_bindings(root: SgNode) -> bool:
    if root.find(any=[{"kind": "augmented_assignment_expression"}, {"kind": "update_expression"}]):
        return True
    return any(not (left := node.field("left")) or left.text() != "module.exports" for node in root.find_all(kind="assignment_expression"))


def _shadows_path_globals(root: SgNode) -> bool:
    for node in root.find_all(any=[{"kind": "identifier"}, {"kind": "shorthand_property_identifier_pattern"}]):
        if node.text() in ("URL", "process", "__dirname", "require"):
            parent = node.parent()
            if parent and parent.field("value") == node and parent.kind() == "variable_declarator":
                continue
            if not parent or parent.kind() not in ("new_expression", "member_expression", "arguments", "call_expression"):
                return True
    return False


@dataclass
class _Paths:
    cwd: Path
    source: Path
    functions: dict[str, str] = field(default_factory=dict[str, str])
    constants: dict[str, SgNode] = field(default_factory=dict[str, "SgNode"])
    scoped: bool = False

    def require(self, name: SgNode, methods: tuple[str, ...] = _PATH_METHODS) -> None:
        if name.kind() == "identifier":
            for method in methods:
                self.functions[f"{name.text()}.{method}"] = method
        elif name.kind() == "object_pattern":
            for item in name.named_children():
                parts = item.text().split(":")
                if parts[0].strip() in methods:
                    self.functions[parts[-1].strip()] = parts[0].strip()

    def imports(self, node: SgNode, methods: tuple[str, ...] = _PATH_METHODS) -> None:
        for clause in node.named_children():
            if clause.kind() != "import_clause":
                continue
            for item in clause.named_children():
                if item.kind() == "named_imports":
                    for entry in item.named_children():
                        if (name := entry.field("name")) and name.text() in methods:
                            self.functions[(entry.field("alias") or name).text()] = name.text()
                else:
                    prefix = item.text() if item.kind() == "identifier" else item.named_children()[-1].text()
                    for method in methods:
                        self.functions[f"{prefix}.{method}"] = method

    def scoped_calls(self, root: SgNode) -> dict[SgNode, _Paths]:
        scopes: dict[SgNode, _Paths] = {}
        if not {_LIST, _HASH}.intersection(self.functions.values()):
            return scopes
        reserved = {name.partition(".")[0] for name in self.functions} | {"URL", "__dirname", "process", "require"}
        for node in root.named_children():
            if node.kind() == "for_in_statement":
                body = node
            else:
                fn = node.field("declaration") if node.kind() == "export_statement" else node
                if not fn or fn.kind() != "function_declaration" or not (params := fn.field("parameters")) or params.named_children():
                    continue
                body = fn.field("body")
            nested = (
                "function_declaration",
                "class_declaration",
                "function_expression",
                "method_definition",
                "catch_clause",
                "generator_function",
            )
            if not body or body.find(any=[{"kind": k} for k in nested]):
                continue
            if any(not _NAME_ORDER.fullmatch(arrow.text()) for arrow in body.find_all(kind="arrow_function")):
                continue
            local = _Paths(self.cwd, self.source, self.functions, self.constants.copy(), scoped=True)
            for var in body.find_all(kind="variable_declarator"):
                statement = var.parent()
                if not statement or statement.parent() != body or statement.children()[0].kind() != "const":
                    break
                name, value = var.field("name"), var.field("value")
                if not name or not value or name.kind() != "identifier" or name.text() in reserved or name.text() in local.constants:
                    break
                local.constants[name.text()] = value
            else:
                if any(
                    not (key := loop.field("left")) or key.kind() != "identifier" or key.text() in reserved or key.text() in local.constants
                    for loop in body.find_all(kind="for_in_statement")
                ):
                    continue
                scopes.update((call, local) for call in body.find_all(kind="call_expression"))
        return scopes

    def hash_call(self, call: SgNode) -> bool:
        if _HASH not in self.functions.values() or not (self.scoped or _module_scope(call)):
            return False
        current = call
        seen: set[SgNode] = set()
        while (fn := current.field("function")) and (args := current.field("arguments")):
            if current in seen:
                return False
            seen.add(current)
            params = args.named_children()
            if self.functions.get(fn.text()) == _HASH:
                return len(params) == 1 and params[0].kind() == "string"
            obj, prop = fn.field("object"), fn.field("property")
            if not obj or not prop or len(params) != 1:
                return False
            if prop.text() == "digest" and current == call:
                if params[0].kind() != "string":
                    return False
            elif prop.text() == "update":
                value = self.constants.get(params[0].text(), params[0])
                read = value.field("function")
                if value.kind() != "string" and not (read and self.functions.get(read.text()) == _FILE):
                    return False
            else:
                return False
            current = self.constants.get(obj.text(), obj)
        return False

    def entry_reads(self, call: SgNode, option: SgNode, folder: str) -> set[SgNode] | None:
        loop = call.parent()
        if not self.scoped or not loop or loop.kind() != "for_in_statement" or loop.field("right") != call:
            return None
        if not re.fullmatch(r"\{\s*withFileTypes\s*:\s*true\s*,?\s*\}", option.text()):
            return None
        binding, op, name, body = loop.field("kind"), loop.field("operator"), loop.field("left"), loop.field("body")
        if not binding or binding.text() != "const" or not op or op.text() != "of" or not name or not body or body.find(kind="for_in_statement"):
            return None
        reads: set[SgNode] = set()
        for use in body.find_all(kind="call_expression"):
            fn, args = use.field("function"), use.field("arguments")
            if not fn or not args:
                continue
            params = args.named_children()
            if fn.text() == f"{name.text()}.isFile" and not params:
                reads.add(use)
            if self.functions.get(fn.text()) != _FILE or not params:
                continue
            join, parts = params[0].field("function"), params[0].field("arguments")
            if join and self.functions.get(join.text()) == "join" and parts:
                pair = parts.named_children()
                if len(pair) == 2 and self.values(pair[0]) == {folder} and pair[1].text() == f"{name.text()}.name":
                    reads.add(use)
        return reads

    def sorted_listing(self, call: SgNode) -> SgNode | None:
        fn, args = call.field("function"), call.field("arguments")
        if not fn or not args or not (method := fn.field("property")) or method.text() != "sort":
            return None
        source = fn.field("object")
        if not source or not (read := source.field("function")) or self.functions.get(read.text()) != _LIST:
            return None
        params = args.named_children()
        if not params:
            return source
        inputs = source.field("arguments")
        if not inputs or len(inputs.named_children()) != 2 or len(params) != 1 or params[0].kind() != "arrow_function":
            return None
        match = _NAME_ORDER.fullmatch(params[0].text())
        if not match or match[1] == match[2]:
            return None
        if any(key in self.constants or key in self.functions or any(fn.startswith(key + ".") for fn in self.functions) for key in match.groups()):
            return None
        return source

    def optional_read(self, call: SgNode) -> tuple[str, SgNode] | None:
        guard = call.parent()
        if not guard or guard.kind() != "ternary_expression" or guard.field("condition") != call or not _module_scope(call):
            return None
        read, fallback, args = guard.field("consequence"), guard.field("alternative"), call.field("arguments")
        if not read or not fallback or fallback.kind() != "string" or not args or len(args.named_children()) != 1:
            return None
        fn, params = read.field("function"), read.field("arguments")
        if not fn or self.functions.get(fn.text()) != _FILE or not params:
            return None
        values = params.named_children()
        if not (len(values) == 1 or len(values) == 2 and values[1].kind() == "string"):
            return None
        paths = self.values(args.named_children()[0])
        if len(paths) != 1 or paths != self.values(values[0]):
            return None
        return paths.pop(), read

    def joins_listing(self, fn: SgNode) -> bool:
        obj, prop = fn.field("object"), fn.field("property")
        if not obj or not prop or prop.text() != "join":
            return False
        value = self.constants.get(obj.text(), obj)
        source = (self.sorted_listing(value) or value).field("function")
        return bool(source and self.functions.get(source.text()) == _LIST and (self.scoped or _module_scope(fn)))

    def fixed_listing(self, value: SgNode) -> tuple[str, SgNode | None] | None:
        if not self.scoped and not _module_scope(value):
            return None
        expr = self.constants.get(value.text(), value)
        names = self.values(expr)
        if len(names) != 1:
            return None
        name = names.pop()
        if ":" in name or name != name.strip() or any(c in name for c in "\t\r\n"):
            return None
        return name, expr if expr.kind() == "new_expression" else None

    def values(self, node: SgNode, seen: frozenset[str] = frozenset()) -> set[str]:
        kind, text = node.kind(), node.text()
        if kind == "string" or kind == "template_string" and "$" not in text:
            return {text[1:-1]}
        if text in ("__dirname", "import.meta.dirname"):
            return {str(self.source.parent)}
        if text == "process.cwd()":
            return {str(self.cwd)}
        if kind == "identifier" and text not in seen and text in self.constants:
            if not self.scoped and any(parent.kind() in ("statement_block", "arrow_function", "method_definition") for parent in node.ancestors()):
                return set()
            return self.values(self.constants[text], seen | {text})
        if kind == "parenthesized_expression" and len(node.named_children()) == 1:
            return self.values(node.named_children()[0], seen)
        if kind == "ternary_expression" and (yes := node.field("consequence")) and (no := node.field("alternative")):
            left, right = self.values(yes, seen), self.values(no, seen)
            return left | right if left and right else set()
        if kind == "new_expression" and (args := node.field("arguments")) and (ctor := node.field("constructor")) and ctor.text() == "URL":
            parts = args.named_children()
            if len(parts) == 2 and parts[1].text() == "import.meta.url":
                return {str(self.source.parent / name) for name in self.values(parts[0], seen)}
        if kind == "call_expression" and (fn := node.field("function")) and (args := node.field("arguments")):
            if self.functions.get(fn.text()) in ("join", "resolve"):
                paths = {""}
                for pos, part in enumerate(args.named_children()):
                    names = self.values(part, seen)
                    if not names or len(paths) > 1 and len(names) > 1 or pos and any(os.path.isabs(name) for name in names):
                        return set()
                    paths = {os.path.join(base, name) for base in paths for name in names}
                return paths
        return set()


@dataclass
class _App:
    config: Path
    inputs: set[Path] = field(default_factory=set[Path])
    directories: set[Path] = field(default_factory=set[Path])
    listings: set[Path] = field(default_factory=set[Path])
    walks: dict[Path, set[ui_config_walk.Walk]] = field(default_factory=dict[Path, set[ui_config_walk.Walk]])
    optional: set[Path] = field(default_factory=set[Path])
    unknown: bool = False
    revisions: dict[Path, tuple[int, int, int]] = field(default_factory=dict[Path, tuple[int, int, int]])

    def targets(self, paths: set[Path], modified: set[Path]) -> set[Path]:
        if self.unknown:
            return paths
        hits = paths & (self.inputs | self.optional | self.walks.keys() | {self.config})
        if self.directories:
            hits.update(p for p in paths if p.parent in self.directories)
        if self.listings:
            hits.update(p for p in paths - modified if p in self.listings or not self.listings.isdisjoint(p.parents))
        if self.walks:
            for path in paths - hits:
                for folder in path.parents:
                    if folder not in self.walks:
                        continue
                    parts = path.relative_to(folder).parts
                    if any(walk.affects(parts, path in modified) for walk in self.walks[folder]):
                        hits.add(path)
                        break
        return hits

    def resolve(self, base: Path, spec: str, workspace: Path) -> Path | None:
        requested = base / spec
        path = Path(os.path.normpath(requested))
        if not spec or any(c in spec for c in "%?#\\") or ".git" in requested.parts or not path.is_relative_to(workspace) or requested.resolve() != path:
            self.unknown = True
            return None
        return path

    def add(self, base: Path, spec: str, workspace: Path, *, listing: bool = False) -> Path | None:
        path = self.resolve(base, spec, workspace)
        if path:
            (self.listings if listing else self.inputs).add(path)
        return path

    def read(self, value: SgNode, paths: _Paths, workspace: Path) -> None:
        names = paths.values(value)
        if names:
            for name in names:
                self.add(self.config.parent, name, workspace)
            return
        if (fn := value.field("function")) and paths.functions.get(fn.text()) == "join" and (args := value.field("arguments")):
            parts = args.named_children()
            if len(parts) > 1 and (last := parts[-1].field("function")) and paths.functions.get(last.text()) == "basename":
                prefix = [paths.values(part) for part in parts[:-1]]
                if all(len(part) == 1 and (not i or not os.path.isabs(next(iter(part)))) for i, part in enumerate(prefix)):
                    folder = os.path.join(*(next(iter(part)) for part in prefix))
                    if directory := self.add(self.config.parent, folder, workspace):
                        self.inputs.discard(directory)
                        self.directories.add(directory)
                        return
        self.unknown = True

    def follow(self, workspace: Path, files: Mapping[Path, str], texts: Mapping[str, str], repos: Sequence[Path]) -> None:
        pending = [self.config]
        seen: set[Path] = set()
        defined: set[tuple[Path, str]] = set()
        called: set[tuple[Path, str]] = set()
        mutations = False
        while pending:
            path = pending.pop()
            if path in seen:
                continue
            seen.add(path)
            oid = files.get(path)
            if oid is None or path.resolve() != path:
                self.unknown = True
                continue
            if oid:
                text = texts.get(oid, "")
            elif path.is_file() and (info := path.stat()).st_size <= reach.LARGEST:
                self.revisions[path] = info.st_dev, info.st_ino, info.st_ctime_ns
                text = path.read_bytes().decode()
            else:
                text = ""
            root = ui_exports.parse_script(path.name, text) if text else None
            if not root:
                self.unknown = True
                continue
            if root.find(any=[{"kind": "with_statement"}, {"kind": "decorator"}]):
                self.unknown = True
            paths = _Paths(self.config.parent, path)
            readers = {"readFileSync", "readFile"}
            imports: dict[str, tuple[Path, str]] = {}
            for node in root.named_children():
                declaration = node.field("declaration") if node.kind() == "export_statement" else node
                if declaration and declaration.kind() == "function_declaration" and (name := declaration.field("name")):
                    defined.add((path, name.text()))
                if node.kind() == "lexical_declaration" and node.children()[0].kind() == "const":
                    for item in node.named_children():
                        if (name := item.field("name")) and (value := item.field("value")):
                            if re.fullmatch(r"""require\(\s*['"](?:node:)?path['"]\s*\)""", value.text()):
                                paths.require(name)
                            elif re.fullmatch(r"""require\(\s*['"](?:node:)?fs['"]\s*\)""", value.text()):
                                paths.require(name, _FS_METHODS)
                            elif name.kind() == "identifier":
                                paths.constants[name.text()] = value
                if not (src := node.field("source")):
                    continue
                if node.kind() == "import_statement" and [x.kind() for x in node.children()[:3]] == ["import", "type", "import_clause"]:
                    continue
                spec = src.text()[1:-1]
                if spec in ("path", "node:path"):
                    paths.imports(node)
                    continue
                if spec in ("crypto", "node:crypto") and node.kind() == "import_statement":
                    methods = node.find_all(kind="import_specifier")
                    if methods and all((name := method.field("name")) and name.text() == _HASH for method in methods):
                        paths.imports(node, (_HASH,))
                        continue
                if spec in ("fs", "node:fs", "fs/promises", "node:fs/promises"):
                    if spec in ("fs", "node:fs") and node.kind() == "import_statement":
                        paths.imports(node, _FS_METHODS)
                    for item in node.find_all(kind="import_specifier"):
                        if (name := item.field("name")) and name.text() in readers:
                            readers.add((item.field("alias") or name).text())
                    continue
                if target := self.dependency(path, spec, workspace, files, pending):
                    for item in node.find_all(kind="import_specifier"):
                        if name := item.field("name"):
                            imports[(item.field("alias") or name).text()] = (target, name.text())
            folder_urls: set[SgNode] = set()
            member_reads: set[SgNode] = set()
            sorted_lists: dict[SgNode, SgNode] = {}
            mutations = mutations or _changes_bindings(root)
            scopes = paths.scoped_calls(root)
            uses_bounded_inputs = False
            if ".pop" in text and _LIST in paths.functions.values():
                for node in root.named_children():
                    fn = node.field("declaration") if node.kind() == "export_statement" else node
                    if not fn or fn.kind() != "function_declaration" or not (params := fn.field("parameters")) or params.named_children():
                        continue
                    if not (body := fn.field("body")) or ".pop" not in body.text():
                        continue
                    local = _Paths(paths.cwd, paths.source, paths.functions, paths.constants.copy(), scoped=True)
                    if not (plan := ui_config_walk.recognize(body, local)):
                        continue
                    seeds, walk, proven = plan
                    for seed in seeds:
                        folder = self.resolve(self.config.parent, seed, workspace)
                        if not folder or folder in repos or not any(folder.is_relative_to(r) for r in repos):
                            self.unknown = True
                        else:
                            self.walks.setdefault(folder, set()).add(walk)
                    uses_bounded_inputs = True
                    member_reads.update(proven)
            for call in root.find_all(kind="call_expression"):
                if call in member_reads:
                    continue
                scope = scopes.get(call, paths)
                fn = call.field("function")
                args = call.field("arguments")
                name = fn.text() if fn else ""
                params = args.named_children() if args else []
                if paths.functions.get(name) == "existsSync" and (guarded := paths.optional_read(call)):
                    spec, reading = guarded
                    if target := self.resolve(self.config.parent, spec, workspace):
                        self.optional.add(target)
                    member_reads.add(reading)
                    uses_bounded_inputs = True
                    continue
                if source := scope.sorted_listing(call):
                    sorted_lists[source] = call
                    if params and (comparison := params[0].field("body")):
                        member_reads.add(comparison)
                    continue
                if scope.hash_call(call):
                    uses_bounded_inputs = True
                    continue
                if paths.functions.get(name) == _LIST:
                    uses_bounded_inputs = True
                    if len(params) not in (1, 2) or not (listing := scope.fixed_listing(params[0])):
                        self.unknown = True
                    else:
                        folder, url = listing
                        directory = self.add(self.config.parent, folder, workspace, listing=True)
                        if directory and len(params) == 2:
                            reads = scope.entry_reads(sorted_lists.get(call, call), params[1], folder)
                            if reads is None:
                                self.unknown = True
                            else:
                                member_reads.update(reads)
                                self.directories.add(directory)
                        if url:
                            folder_urls.add(url)
                    continue
                if paths.functions.get(name) in _PATH_METHODS or name == "process.cwd" or (fn and scope.joins_listing(fn)):
                    continue
                if name in ("require", "import") and params and params[0].kind() == "string":
                    spec = params[0].text()[1:-1]
                    if spec not in ("fs", "node:fs", "node:path", "path"):
                        self.dependency(path, spec, workspace, files, pending)
                elif params and (name in readers or paths.functions.get(name) == _FILE or _READ.fullmatch(name)):
                    uses_bounded_inputs |= scope.scoped
                    self.read(params[0], scope, workspace)
                elif name not in ("String", "Number", "Boolean", "JSON.parse", "Object.freeze") and not name.endswith((".trim", ".toString")):
                    called.add(imports.get(name, (path, name)))
            if uses_bounded_inputs and (_shadows_path_globals(root) or mutations):
                self.unknown = True
            for obj in root.find_all(kind="new_expression"):
                if obj not in folder_urls:
                    self.read(obj, paths, workspace)
        if not called.issubset(defined) or (mutations and (self.listings or self.walks or self.optional)):
            self.unknown = True

    def dependency(self, source: Path, spec: str, workspace: Path, files: Mapping[Path, str], pending: list[Path]) -> Path | None:
        if not spec.startswith(("./", "../")) or not (target := self.add(source.parent, spec, workspace)):
            self.unknown = True
            return None
        if target not in files:
            choices = {p for ext in _CODE for p in (Path(str(target) + ext), target / ("index" + ext)) if p in files}
            if len(choices) != 1:
                self.unknown = True
                return None
            self.inputs.remove(target)
            target = choices.pop()
            self.inputs.add(target)
        if target.suffix in _CODE:
            pending.append(target)
        elif target.suffix != ".json":
            self.unknown = True
        return target


@dataclass
class Inputs:
    workspace: Path
    apps: dict[Path, list[_App]] = field(default_factory=dict[Path, list[_App]])
    old: dict[Path, list[_App]] = field(default_factory=dict[Path, list[_App]])
    pages: dict[Path, set[str]] = field(default_factory=dict[Path, set[str]])
    locate: Callable[[str], routes.NextPage | None] = field(default_factory=lambda: cache(routes.nextjs_page), init=False, repr=False, compare=False)
    dirty: set[str] = field(default_factory=set[str])
    modified: set[Path] = field(default_factory=set[Path])

    def page(self, repo: Path, name: str) -> None:
        if name.rsplit("/", 1)[-1] in ("page.tsx", "page.ts", "page.jsx", "page.js"):
            if page := self.locate(name):
                self.pages.setdefault(repo / page.root, set()).add(page.url)

    def dirty_inputs(self) -> set[str]:
        sources = {self.workspace / name for name in self.dirty}
        paths: set[str] = set()
        for snapshot in (self.old, self.apps):
            for apps in snapshot.values():
                for app in apps:
                    paths.update(p.relative_to(self.workspace).as_posix() for p in app.targets(sources, self.modified))
        return paths

    def affected(self, paths: Collection[str]) -> dict[Path, dict[Path, str]]:
        targets = {self.workspace / path for path in paths}
        affected: dict[Path, dict[Path, str]] = {}
        if targets:
            for snapshot in (self.old, self.apps):
                for repo, apps in snapshot.items():
                    for app in apps:
                        hit = app.targets(targets, self.modified)
                        if hit:
                            affected.setdefault(repo, {})[app.config] = min(hit).relative_to(self.workspace).as_posix()
        return affected

    def consumers(self, paths: Collection[str], trees: Mapping[str, str]) -> dict[str, str]:
        result = dict(trees)
        for repo in self.affected(paths):
            key = receipts.canonical_repo_key(repo, self.workspace)
            if key not in result:
                result[key] = receipts.git_tree_sha_for_commit(repo) or ""
        return result

    def binding(self, repo: Path, captured: Collection[str]) -> str | None:
        required: set[Path] = set()
        listings: set[Path] = set()
        directories: set[Path] = set()
        optional: set[Path] = set()
        walks: dict[Path, set[ui_config_walk.Walk]] = {}
        selected = set(captured)
        versions: dict[Path, tuple[int, int, int]] = {}
        for app in self.apps.get(repo, ()):
            app_pages = self.pages.get(app.config.parent, set())
            if app_pages.isdisjoint(selected) and not any("[" in p for p in app_pages):
                continue
            if app.unknown:
                return None
            if app.inputs or app.directories or app.listings or app.walks or app.optional:
                required.update(app.inputs | {app.config})
                directories.update(app.directories)
                listings.update(app.listings)
                optional.update(app.optional)
                for root, rules in app.walks.items():
                    walks.setdefault(root, set()).update(rules)
                if any(path in versions and versions[path] != stamp for path, stamp in app.revisions.items()):
                    return None
                versions.update(app.revisions)
        if not required:
            return ""
        membership = hashlib.sha256()
        try:
            absent = optional - versions.keys()
            if any(_optional_file(path) != versions.get(path) for path in optional):
                return None
            required.update(optional - absent)
            for path in sorted(absent):
                membership.update(b"\0absent\0" + os.fsencode(path.relative_to(self.workspace)) + b"\0")
            pending = list(directories | listings | walks.keys())
            heapq.heapify(pending)
            scheduled = set(pending)
            while pending:
                folder = heapq.heappop(pending)
                stamp = _identity(folder)
                if folder.resolve() != folder or versions.setdefault(folder, stamp) != stamp:
                    return None
                names: list[bytes] = []
                rules = walks.get(folder, set[ui_config_walk.Walk]())
                with os.scandir(folder) as entries:
                    for entry in entries:
                        if entry.is_symlink() or ((folder in listings or rules) and entry.name == ".git"):
                            return None
                        if folder in directories and not entry.is_dir():
                            required.add(Path(entry.path))
                        if folder in listings:
                            names.append(os.fsencode(entry.name))
                        if not rules:
                            continue
                        active = {walk for walk in rules if walk.includes(entry.name)}
                        if not active:
                            continue
                        member = Path(entry.path)
                        info = entry.stat(follow_symlinks=False)
                        mode = info.st_mode
                        observed = info.st_dev, info.st_ino, info.st_ctime_ns
                        if versions.setdefault(member, observed) != observed:
                            return None
                        if stat.S_ISDIR(mode):
                            names.append(b"D\0" + os.fsencode(entry.name))
                            descend = {walk for walk in active if walk.recursive}
                            if descend:
                                walks.setdefault(member, set()).update(descend)
                                if member not in scheduled:
                                    heapq.heappush(pending, member)
                                    scheduled.add(member)
                        elif stat.S_ISREG(mode) and info.st_nlink == 1 and entry.name == entry.name.rstrip():
                            names.append(b"F\0" + os.fsencode(entry.name))
                            required.add(member)
                        else:
                            return None
                if folder in listings or rules:
                    membership.update(os.fsencode(folder.relative_to(self.workspace)) + b"\0")
                    membership.update(b"\0".join(sorted(names)) + b"\0\0")
            for path in required:
                if not path.is_file() or path.resolve() != path:
                    return None
                versions.setdefault(path, _identity(path))
            fp = receipts.compute_tree_fingerprint(self.workspace, [p.relative_to(self.workspace).as_posix() for p in required])
            for root in radar.discover_repos(self.workspace):
                key = receipts.canonical_repo_key(root, self.workspace)
                if (tree := fp.repo_trees.get(key)) and receipts.git_tree_sha_for_commit(root, tree) != tree:
                    return None
            if any(_optional_file(p) is not None for p in absent) or any(_identity(p) != stamp or p.resolve() != p for p, stamp in versions.items()):
                return None
        except OSError, ValueError:
            return None
        others = dict(fp.repo_trees)
        others.pop(receipts.canonical_repo_key(repo, self.workspace), None)
        digest = hashlib.sha256(f"{receipts.tree_subject(others)}:{fp.files_digest}".encode())
        if listings or walks or absent:
            digest.update(membership.digest())
        return digest.hexdigest()

    def binding_for(self, key: str, routes: Collection[str], receipt: Mapping[str, Any] | None) -> str | None:
        for repo in self.apps:
            if receipts.canonical_repo_key(repo, self.workspace) == key:
                return self.binding(repo, set(routes).union(receipt["routes"] if receipt else ()))
        return ""

    @staticmethod
    def matches(receipt: Mapping[str, Any], value: str) -> bool:
        return bool(receipt["captures"]) and all(cap.get("config_inputs", "") == value for cap in receipt["captures"])


def inspect(workspace: Path, repos: Sequence[Path] | None = None, ref: str = "") -> Inputs:
    found = Inputs(workspace)
    before: dict[Path, str] = {}
    current: dict[Path, str] = {}
    texts: dict[str, str] = {}
    roots = list(repos) if repos is not None else radar.discover_repos(workspace)
    with within(12):
        trees = {repo: receipts.git_tree_sha_for_commit(repo, ref or "HEAD") for repo in roots}
        if not ref and not any(
            calm_git.look(
                repo, "ls-files", "--cached", "--others", "--exclude-standard", *([f"--with-tree={tree}"] if tree else []), "--", ":(glob)**/next.config.*"
            )
            for repo, tree in trees.items()
        ):
            return found
        for repo, tree in trees.items():
            entries = calm_git.look(repo, "ls-tree", "-rlz", tree) if tree else b""
            dirty = {} if ref else dict(parity.dirty_entries(repo))
            needed: set[str] = set()
            for row in entries.split(b"\0"):
                if not row:
                    continue
                head, _, raw = row.partition(b"\t")
                name = os.fsdecode(raw)
                mode, _, blob, size = head.split()
                path = repo / name
                oid = blob.decode() if mode.startswith(b"100") and int(size) <= reach.LARGEST else "unreadable"
                if not ref:
                    before[path] = oid if name in dirty else ""
                if name not in dirty:
                    found.page(repo, name)
                    current[path] = oid if ref else ""
                if (ref or name in dirty) and path.suffix in _CODE and oid != "unreadable":
                    needed.add(oid)
            for name in dirty:
                path = repo / name
                found.dirty.add(path.relative_to(workspace).as_posix())
                if path.is_file():
                    current[path] = ""
                    if path in before and before[path] != "unreadable" and not path.is_symlink():
                        found.modified.add(path)
                    found.page(repo, name)
            texts.update(reach.texts(repo, [(oid, oid) for oid in needed]))
        for names, apps in ((before, found.old), (current, found.apps)):
            for config in names:
                if not _CONFIG.fullmatch(config.name):
                    continue
                owner = next(r for r in reversed(roots) if config.is_relative_to(r))
                app = _App(config)
                apps.setdefault(owner, []).append(app)
                try:
                    app.follow(workspace, names, texts, roots)
                    if not ref and apps is found.apps:
                        for folder in app.listings | app.walks.keys() | {p.parent for p in app.optional}:
                            if not folder.is_dir():
                                app.unknown = True
                            else:
                                app.revisions[folder] = _identity(folder)
                        for candidate in app.optional:
                            if stamp := _optional_file(candidate):
                                app.revisions[candidate] = stamp
                except OSError, ValueError, ImportError, IndexError, RuntimeError:
                    app.unknown = True
    return found
