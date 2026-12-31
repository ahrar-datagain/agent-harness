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
class _App:
    config: Path
    inputs: set[Path] = field(default_factory=set[Path])
    unknown: bool = False
    revisions: dict[Path, int] = field(default_factory=dict[Path, int])

    def targets(self, paths: set[Path]) -> set[Path]:
        return paths if self.unknown else paths & (self.inputs | {self.config})

    def add(self, base: Path, spec: str, workspace: Path) -> Path | None:
        path = Path(os.path.normpath(base / spec))
        if not spec or any(c in spec for c in "%?#\\") or not path.is_relative_to(workspace) or path.resolve() != path:
            self.unknown = True
            return None
        self.inputs.add(path)
        return path

    def read(self, value: SgNode, source: Path, workspace: Path) -> None:
        if value.kind() == "string":
            self.add(self.config.parent, value.text()[1:-1], workspace)
            return
        if value.kind() == "new_expression" and (args := value.field("arguments")) and (ctor := value.field("constructor")) and ctor.text() == "URL":
            match args.named_children():
                case [name, base] if name.kind() == "string" and base.text() == "import.meta.url":
                    self.add(source.parent, name.text()[1:-1], workspace)
                    return
                case _:
                    pass
        self.unknown = True

    def follow(self, workspace: Path, files: Mapping[Path, str], texts: Mapping[str, str]) -> None:
        pending = [self.config]
        seen: set[Path] = set()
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
            for obj in root.find_all(kind="new_expression"):
                if not (ctor := obj.field("constructor")) or ctor.text() != "URL":
                    self.unknown = True
                else:
                    self.read(obj, path, workspace)
            readers = {"readFileSync", "readFile"}
            for node in root.named_children():
                if not (src := node.field("source")):
                    continue
                if node.kind() == "import_statement" and [x.kind() for x in node.children()[:3]] == ["import", "type", "import_clause"]:
                    continue
                spec = src.text()[1:-1]
                if spec in ("fs", "node:fs", "fs/promises", "node:fs/promises"):
                    for item in node.find_all(kind="import_specifier"):
                        if (name := item.field("name")) and name.text() in readers:
                            readers.add((item.field("alias") or name).text())
                    continue
                self.dependency(path, spec, workspace, files, pending)
            for call in root.find_all(kind="call_expression"):
                fn = call.field("function")
                args = call.field("arguments")
                name = fn.text() if fn else ""
                params = args.named_children() if args else []
                if name in ("require", "import") and params and params[0].kind() == "string":
                    spec = params[0].text()[1:-1]
                    if spec not in ("fs", "node:fs"):
                        self.dependency(path, spec, workspace, files, pending)
                elif params and (name in readers or _READ.fullmatch(name)):
                    self.read(params[0], path, workspace)
                elif name not in ("String", "Number", "Boolean", "JSON.parse", "Object.freeze") and not name.endswith((".trim", ".toString")):
                    self.unknown = True

    def dependency(self, source: Path, spec: str, workspace: Path, files: Mapping[Path, str], pending: list[Path]) -> None:
        if not spec.startswith(("./", "../")) or not (target := self.add(source.parent, spec, workspace)):
            self.unknown = True
            return
        if target not in files:
            choices = {p for ext in _CODE for p in (Path(str(target) + ext), target / ("index" + ext)) if p in files}
            if len(choices) != 1:
                self.unknown = True
                return
            self.inputs.remove(target)
            target = choices.pop()
            self.inputs.add(target)
        if target.suffix in _CODE:
            pending.append(target)
        elif target.suffix != ".json":
            self.unknown = True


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
            if app.inputs:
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

    def matches(self, receipt: Mapping[str, Any], needed: Collection[str] = ()) -> bool:
        value: str | None = ""
        for repo in self.apps:
            if receipts.canonical_repo_key(repo, self.workspace) == receipt["repo"]:
                value = self.binding(repo, set(receipt["routes"]).union(needed))
                break
        return value is not None and bool(receipt["captures"]) and all(cap.get("config_inputs", "") == value for cap in receipt["captures"])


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
