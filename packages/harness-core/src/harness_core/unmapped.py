"""Advisory test selection reports. Neither discards nor executes tests."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import sqlite3
import time
import tokenize
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final, cast

from harness_core import (
    files,
    parity,
    paths,
    radar,
    verify,
    verify_plan,
    verify_policy,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import git

LIMITATIONS = (
    "Import advice checks Python test_*.py, *_test.py and mapped Python tests. "
    "This misses dynamic imports, calls through another module, and JavaScript or TypeScript imports. "
    "Dotted suffixes can match multiple packages. A single-part import under a nested root "
    "other than src can be missed. Selection does not measure coverage."
)
# Limit display only. All importers contribute to both counts.
_SAMPLE = 10
SOURCE_SUFFIXES = (".py", *verify.JS_SUFFIXES)
_SKIP = {".git", ".venv", "venv", "node_modules", "__pycache__", ".tox", ".nox"}


_MAX_CACHE_ROWS: Final = 20_000
_PARSER_VERSION: Final = "python-imports-v2"
_CACHE_DDL: Final = """
CREATE TABLE IF NOT EXISTS file_symbols(
  repo_key TEXT NOT NULL,
  rel_path TEXT NOT NULL,
  blob_sha TEXT NOT NULL,
  parser_version TEXT NOT NULL,
  symbols_json TEXT NOT NULL DEFAULT '[]',
  updated_at INTEGER NOT NULL,
  PRIMARY KEY(repo_key, rel_path, blob_sha, parser_version)
) STRICT;
CREATE INDEX IF NOT EXISTS file_symbols_time ON file_symbols(updated_at);
"""


def _cache_db_path(config: paths.HarnessPaths, workspace: Path) -> Path:
    return config.state / "context-cache" / (radar.workspace_id(workspace) + ".sqlite3")


@contextmanager
def _open_cache_db(
    config: paths.HarnessPaths, workspace: Path, *, write: bool = False
) -> Any:
    path = _cache_db_path(config, workspace)
    if not write and not path.is_file():
        yield None
        return
    if write:
        files.ensure_private_dir(path.parent, base=config.state)
    conn = files.open_sqlite(path, write=write, timeout=3.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=3000")
        if write:
            files.share_sqlite(conn)
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_CACHE_DDL)
            os.chmod(path, 0o600)
            conn.execute("BEGIN IMMEDIATE")
        with conn:
            yield conn
    finally:
        conn.close()


def _files(repo: Path, suffixes: tuple[str, ...]) -> Iterator[Path]:
    """One working-tree inventory including new files, never follow a test link."""
    if (repo / ".git").exists():
        data = git(
            repo,
            "ls-files",
            "-coz",
            "--exclude-standard",
            "--",
            *("*" + s for s in suffixes),
        )
        for name in set(data.split(b"\0")) - {b""}:
            path = Path(os.fsdecode(name))
            full = repo / path
            if full.is_file() and full.resolve() == full:
                yield path
        return

    def fail(error: OSError) -> None:
        raise error

    for folder, dirs, names in repo.walk(on_error=fail):
        dirs[:] = [
            d for d in dirs if d not in _SKIP and not (folder / d / ".git").exists()
        ]
        for name in names:
            if name.endswith(suffixes):
                path = folder / name
                if not path.is_symlink() and path.is_file():
                    yield path.relative_to(repo)


def declared_tests(policy: verify_policy.VerifyPolicy) -> set[str]:
    return {test for tests in policy.mappings.values() for test in tests}


def is_source(path: Path, declared: set[str]) -> bool:
    """Classify a workspace-relative path for the inventory, import report and strict check."""
    return (
        path.name.endswith(SOURCE_SUFFIXES)
        and not verify.is_test_file(path)
        and path.name != "conftest.py"
        and path.as_posix() not in declared
    )


@workspace_policy.only_shows()
def inventory(ws: Path) -> dict[str, Any]:
    """Report source files for which the normal selector finds no tests, and the repositories that can't be read."""
    policy = verify_policy.load(ws)
    declared = declared_tests(policy)

    def untested(repo: Path) -> list[str]:
        sources = [
            path.as_posix()
            for path in _files(repo, SOURCE_SUFFIXES)
            if is_source((repo / path).relative_to(ws), declared)
        ]
        return verify.select_tests(ws, repo, sources, policy).untested

    found, broken = parity.apart(radar.discover_repos(ws) or [ws], untested)
    missing = [name for names in found.values() for name in names]
    return {
        "count": len(missing),
        "unmapped": sorted(missing),
        "unread": [str(repo) for repo in broken],
        "limitations": LIMITATIONS,
    }


def _modules(path: str) -> set[str]:
    """Include possible import roots within a checkout, without matching every bare stem."""
    parts = Path(path).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    names = {".".join(parts)}
    names.update(".".join(parts[i:]) for i in range(1, len(parts) - 1))
    if len(parts) >= 2 and parts[-2] == "src":
        names.add(parts[-1])
    return names


def parse_imports(path: str, text: str) -> list[dict[str, Any]]:
    try:
        tree = ast.parse(text)
    except SyntaxError, ValueError, RecursionError:
        return [{"error": True}]
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = path.removesuffix(".py").split("/")[: -node.level]
                if not parent:
                    continue
                base = ".".join([*parent, base]).rstrip(".")
            names.add(base)
            names.update(
                f"{base}.{item.name}" for item in node.names if item.name != "*"
            )
    return [{"modules": sorted(names)}]


def _cached_imports(
    config: paths.HarnessPaths,
    workspace: Path,
    file_entries: list[tuple[str, str, str]],
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    ts = int(time.time())
    digests: dict[tuple[str, str], tuple[str, str]] = {}
    for repo_key, rel_path, text in file_entries:
        sha = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:32]
        digests[(repo_key, rel_path)] = (sha, text)

    results: dict[tuple[str, str], list[dict[str, Any]]] = {}
    lookup_keys = [
        {"repo_key": rk, "rel_path": rp, "blob_sha": sha}
        for (rk, rp), (sha, _) in digests.items()
    ]

    try:
        with _open_cache_db(config, workspace, write=False) as ro:
            if ro is not None:
                rows = ro.execute(
                    """SELECT fs.repo_key, fs.rel_path, fs.blob_sha, fs.symbols_json
                       FROM json_each(?) j
                       CROSS JOIN file_symbols fs
                         ON fs.repo_key = json_extract(j.value, '$.repo_key')
                        AND fs.rel_path = json_extract(j.value, '$.rel_path')
                        AND fs.blob_sha = json_extract(j.value, '$.blob_sha')
                       WHERE fs.parser_version = ?""",
                    (json.dumps(lookup_keys, separators=(",", ":")), _PARSER_VERSION),
                ).fetchall()
                for r in rows:
                    results[(str(r["repo_key"]), str(r["rel_path"]))] = cast(
                        list[dict[str, Any]], json.loads(str(r["symbols_json"]))
                    )
    except sqlite3.Error:
        results.clear()

    misses: list[dict[str, Any]] = []
    for (rk, rp), (sha, text) in digests.items():
        if (rk, rp) in results:
            continue
        imports = parse_imports(rp, text)
        results[(rk, rp)] = imports
        misses.append(
            {
                "repo_key": rk,
                "rel_path": rp,
                "blob_sha": sha,
                "symbols_json": json.dumps(imports, separators=(",", ":")),
            }
        )

    if misses:
        try:
            with _open_cache_db(config, workspace, write=True) as rw:
                assert rw is not None
                rw.execute(
                    """INSERT OR REPLACE INTO file_symbols(
                         repo_key, rel_path, blob_sha, parser_version, symbols_json, updated_at
                       )
                       SELECT json_extract(j.value, '$.repo_key'),
                              json_extract(j.value, '$.rel_path'),
                              json_extract(j.value, '$.blob_sha'),
                              ?,
                              json_extract(j.value, '$.symbols_json'),
                              ?
                       FROM json_each(?) AS j""",
                    (
                        _PARSER_VERSION,
                        ts,
                        json.dumps(misses, separators=(",", ":")),
                    ),
                )
                cnt_row = rw.execute("SELECT COUNT(*) FROM file_symbols").fetchone()
                if cnt_row is not None and int(cnt_row[0]) > _MAX_CACHE_ROWS:
                    rw.execute(
                        """DELETE FROM file_symbols WHERE rowid IN (
                             SELECT rowid FROM file_symbols ORDER BY updated_at ASC LIMIT ?
                           )""",
                        (int(cnt_row[0]) - _MAX_CACHE_ROWS,),
                    )
        except sqlite3.Error, OSError:
            return results
    return results


def _cached_names(rows: object) -> list[str] | None:
    """An incomplete or malformed AST record must not look like zero imports."""
    if not isinstance(rows, list) or not rows:
        return None
    first: object = cast(list[object], rows)[0]
    if not isinstance(first, dict):
        return None
    values = cast(dict[str, object], first).get("modules")
    if not isinstance(values, list):
        return None
    names = cast(list[object], values)
    return (
        cast(list[str], names) if all(isinstance(item, str) for item in names) else None
    )


def import_gaps(
    config: paths.HarnessPaths,
    ws: Path,
    grouped: dict[Path, list[str]],
    plans: dict[Path, list[verify_plan.Plan]],
    policy: verify_policy.VerifyPolicy,
    *,
    selected_imports: dict[str, set[str]] | None = None,
) -> dict[str, Any]:
    """Index tests once per checkout, independent of the number of sources."""
    declared = declared_tests(policy)
    sources: dict[tuple[str, str], list[str]] = defaultdict(list)
    entries: list[tuple[str, str, str]] = []
    incomplete: list[str] = []
    for repo, changed in grouped.items():
        key = repo.relative_to(ws).as_posix()
        has_sources = False
        for source in changed:
            full = (repo / source).relative_to(ws).as_posix()
            if source.endswith(".py") and is_source(Path(full), declared):
                for module in _modules(source):
                    sources[key, module].append(full)
                has_sources = True
        if not has_sources:
            continue
        selected = {t for plan in plans.get(repo, []) for t in plan.tests}
        try:
            for path in _files(repo, (".py",)):
                test = path.as_posix()
                name = (repo / path).relative_to(ws).as_posix()
                if test in selected:
                    if selected_imports is None:
                        continue
                    selected_imports[name] = set()
                elif not (verify.is_test_file(path) or name in declared):
                    continue
                try:
                    with tokenize.open(repo / path) as stream:
                        entries.append((key, test, stream.read()))
                except OSError, SyntaxError, UnicodeError:
                    incomplete.append(name)
        except HarnessError, OSError:
            incomplete.append(key)

    counts: Counter[str] = Counter()
    samples: dict[str, list[str]] = defaultdict(list)
    distinct: set[str] = set()
    if entries:
        try:
            facts = _cached_imports(config, ws, entries)
        except HarnessError, OSError, ValueError, TypeError:
            facts = {
                (key, test): parse_imports(test, text) for key, test, text in entries
            }
        for (key, test), rows in sorted(facts.items()):
            name = (Path(key) / test).as_posix()
            modules = _cached_names(rows)
            if modules is None:
                incomplete.append(name)
                continue
            matched = {
                src for module in modules for src in sources.get((key, module), ())
            }
            if selected_imports is not None and name in selected_imports:
                selected_imports[name] = matched
                continue
            if matched:
                distinct.add(name)
            for source in matched:
                counts[source] += 1
                if counts[source] <= _SAMPLE:
                    samples[source].append(name)

    details: dict[str, Any] = {}
    for source in sorted({src for names in sources.values() for src in names}):
        sample = samples[source]
        key = policy.prefix + source
        targets = list(
            dict.fromkeys(
                policy.prefix + name
                for name in (*policy.mappings.get(source, ()), *sample)
            )
        )
        details[source] = {
            "count": counts[source],
            "tests": sample,
            "mapping": f"{json.dumps(key, ensure_ascii=False)} = {json.dumps(targets, ensure_ascii=False)}"
            if sample
            else "",
        }
    return {
        "count": len(distinct) if sources and not incomplete else None,
        "tests": sorted(distinct),
        "sources": details,
        "incomplete": sorted(incomplete)[:_SAMPLE],
        "limitations": LIMITATIONS,
    }
