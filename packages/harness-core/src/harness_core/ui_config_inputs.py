from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from harness_core import calm_git, parity, radar, reach, receipts, routes, ui_exports
from harness_core.leak.repository import within

if TYPE_CHECKING:
    from ast_grep_py import SgNode


_CONFIG = re.compile(r"next\.config\.[cm]?[jt]s")
_CODE = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
_READ = re.compile(r"(?:[\w$]+\.)?(?:readFileSync|readFile)$")


def app_root(repo: Path, page: str) -> Path | None:
    parts = Path(page).parts
    for i, part in enumerate(parts[:-1]):
        if part == "app" and (not i or parts[i - 1] in ("src", "web", "frontend") or i >= 2 and parts[i - 2] == "apps"):
            return repo.joinpath(*parts[: i - 1 if i and parts[i - 1] == "src" else i])
    return None


@dataclass
class _Paths:
    cwd: Path
    source: Path
    functions: dict[str, str] = field(default_factory=dict[str, str])
    constants: dict[str, SgNode] = field(default_factory=dict[str, "SgNode"])

    def require(self, name: SgNode) -> None:
        if name.kind() == "identifier":
            for method in ("join", "resolve", "basename"):
                self.functions[f"{name.text()}.{method}"] = method
        elif name.kind() == "object_pattern":
            for item in name.named_children():
                parts = item.text().split(":")
                if parts[0].strip() in ("join", "resolve", "basename"):
                    self.functions[parts[-1].strip()] = parts[0].strip()

    def imports(self, node: SgNode) -> None:
        for clause in node.named_children():
            if clause.kind() != "import_clause":
                continue
            for item in clause.named_children():
                if item.kind() == "named_imports":
                    for entry in item.named_children():
                        if (name := entry.field("name")) and name.text() in ("join", "resolve", "basename"):
                            self.functions[(entry.field("alias") or name).text()] = name.text()
                else:
                    prefix = item.text() if item.kind() == "identifier" else item.named_children()[-1].text()
                    for method in ("join", "resolve", "basename"):
                        self.functions[f"{prefix}.{method}"] = method

    def values(self, node: SgNode, seen: frozenset[str] = frozenset()) -> set[str]:
        kind, text = node.kind(), node.text()
        if kind == "string" or kind == "template_string" and "$" not in text:
            return {text[1:-1]}
        if text in ("__dirname", "import.meta.dirname"):
            return {str(self.source.parent)}
        if text == "process.cwd()":
            return {str(self.cwd)}
        if kind == "identifier" and text not in seen and text in self.constants:
            if any(parent.kind() in ("statement_block", "arrow_function", "method_definition") for parent in node.ancestors()):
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
    unknown: bool = False
    revisions: dict[Path, int] = field(default_factory=dict[Path, int])

    def targets(self, paths: set[Path]) -> set[Path]:
        if self.unknown:
            return paths
        hits = paths & (self.inputs | {self.config})
        if self.directories:
            hits.update(p for p in paths if p.parent in self.directories)
        return hits

    def add(self, base: Path, spec: str, workspace: Path) -> Path | None:
        requested = base / spec
        path = Path(os.path.normpath(requested))
        if not spec or any(c in spec for c in "%?#\\") or ".git" in requested.parts or not path.is_relative_to(workspace) or requested.resolve() != path:
            self.unknown = True
            return None
        self.inputs.add(path)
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

    def follow(self, workspace: Path, files: Mapping[Path, str], texts: Mapping[str, str]) -> None:
        pending = [self.config]
        seen: set[Path] = set()
        defined: set[tuple[Path, str]] = set()
        called: set[tuple[Path, str]] = set()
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
                self.revisions[path] = info.st_ctime_ns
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
                if spec in ("fs", "node:fs", "fs/promises", "node:fs/promises"):
                    for item in node.find_all(kind="import_specifier"):
                        if (name := item.field("name")) and name.text() in readers:
                            readers.add((item.field("alias") or name).text())
                    continue
                if target := self.dependency(path, spec, workspace, files, pending):
                    for item in node.find_all(kind="import_specifier"):
                        if name := item.field("name"):
                            imports[(item.field("alias") or name).text()] = (target, name.text())
            for obj in root.find_all(kind="new_expression"):
                self.read(obj, paths, workspace)
            for call in root.find_all(kind="call_expression"):
                fn = call.field("function")
                args = call.field("arguments")
                name = fn.text() if fn else ""
                params = args.named_children() if args else []
                if name in paths.functions or name == "process.cwd":
                    continue
                if name in ("require", "import") and params and params[0].kind() == "string":
                    spec = params[0].text()[1:-1]
                    if spec not in ("fs", "node:fs", "node:path", "path"):
                        self.dependency(path, spec, workspace, files, pending)
                elif params and (name in readers or _READ.fullmatch(name)):
                    self.read(params[0], paths, workspace)
                elif name not in ("String", "Number", "Boolean", "JSON.parse", "Object.freeze") and not name.endswith((".trim", ".toString")):
                    called.add(imports.get(name, (path, name)))
        if not called.issubset(defined):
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

    dirty: set[str] = field(default_factory=set[str])

    def page(self, repo: Path, name: str) -> None:
        if name.rsplit("/", 1)[-1] in ("page.tsx", "page.ts", "page.jsx", "page.js"):
            if (owner := app_root(repo, name)) and (url := routes.nextjs_url_from_rel(name)):
                self.pages.setdefault(owner, set()).add(url)

    def dirty_inputs(self) -> set[str]:
        sources = {self.workspace / name for name in self.dirty}
        paths: set[str] = set()
        for snapshot in (self.old, self.apps):
            for apps in snapshot.values():
                for app in apps:
                    paths.update(p.relative_to(self.workspace).as_posix() for p in app.targets(sources))
        return paths

    def affected(self, paths: Collection[str]) -> dict[Path, dict[Path, str]]:
        targets = {self.workspace / path for path in paths}
        affected: dict[Path, dict[Path, str]] = {}
        if targets:
            for snapshot in (self.old, self.apps):
                for repo, apps in snapshot.items():
                    for app in apps:
                        hit = app.targets(targets)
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
        selected = set(captured)
        versions: dict[Path, int] = {}
        for app in self.apps.get(repo, ()):
            app_pages = self.pages.get(app.config.parent, set())
            if app_pages.isdisjoint(selected) and not any("[" in p for p in app_pages):
                continue
            if app.unknown:
                return None
            if app.inputs or app.directories:
                try:
                    for folder in app.directories:
                        versions[folder] = folder.stat().st_ctime_ns
                        for file in folder.iterdir():
                            if file.is_symlink():
                                return None
                            if not file.is_dir():
                                required.add(file)
                except OSError:
                    return None
                required.update(app.inputs | {app.config})
                versions.update(app.revisions)
        if not required:
            return ""
        try:
            for path in required:
                if not path.is_file() or path.resolve() != path:
                    return None
                versions.setdefault(path, path.stat().st_ctime_ns)
            fp = receipts.compute_tree_fingerprint(self.workspace, [p.relative_to(self.workspace).as_posix() for p in required])
            for root in radar.discover_repos(self.workspace):
                key = receipts.canonical_repo_key(root, self.workspace)
                if (tree := fp.repo_trees.get(key)) and receipts.git_tree_sha_for_commit(root, tree) != tree:
                    return None
            if any(p.stat().st_ctime_ns != stamp for p, stamp in versions.items()):
                return None
        except OSError:
            return None
        others = dict(fp.repo_trees)
        others.pop(receipts.canonical_repo_key(repo, self.workspace), None)
        return hashlib.sha256(f"{receipts.tree_subject(others)}:{fp.files_digest}".encode()).hexdigest()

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
                    app.follow(workspace, names, texts)
                except OSError, ValueError, ImportError, IndexError, RuntimeError:
                    app.unknown = True
    return found
