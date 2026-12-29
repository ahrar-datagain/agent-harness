"""Offline file review. Compare one source file with its earlier version without executing either."""

from __future__ import annotations

import argparse
import ast
import json
import re
import stat
import sys
import tokenize
from collections import Counter
from pathlib import Path
from typing import NamedTuple

# Hints, never proof of a regression. Batching, cost and side effects require observation.
CALLS = {
    "database": "execute executemany scalar scalars fetch fetchrow fetchval find_one count_documents commit flush refresh bulk_write",
    "remote": "request urlopen post put patch publish send send_message delay apply_async produce execute_activity chat invoke",
    "cache": "mget mset incr hget hset pipeline",
    "materialize": "all fetchall read_bytes read_text",
}
RECEIVERS = {
    "db": "database",
    "session": "database",
    "cursor": "database",
    "repo": "database",
    "redis": "cache",
    "cache": "cache",
    "http": "remote",
    "client": "remote",
    "requests": "remote",
}
SQL = {
    "deep_offset": r"\boffset\s+(?!0\b)(?:\d|[$?:%])",
    "row_trigger": r"\bfor\s+each\s+row\b",
    "full_refresh": r"\brefresh\s+materialized\s+view\b",
    "broad_select": r"\bselect\s+\*\s+from\b",
}
LOOPS = (ast.For, ast.AsyncFor, ast.While)
COMPS = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
SCOPES = FUNCS + (ast.ClassDef, ast.Lambda)


class Hit(NamedTuple):
    scope: str
    kind: str
    line: int


def call_kind(call: ast.Call) -> str | None:
    f = call.func
    name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
    for kind, words in CALLS.items():
        if name in words.split():
            return kind
    if isinstance(f, ast.Attribute) and name in {
        "get",
        "set",
        "delete",
        "load",
        "find",
        "count",
        "filter",
    }:
        receiver = (
            getattr(f.value, "id", getattr(f.value, "attr", "")).lower().strip("_")
        )
        return RECEIVERS.get(receiver)
    return None


def inspect_python(source: str) -> list[Hit]:
    root = ast.parse(source)
    hits = []
    functions, classes = set(), set()
    direct = {}
    edges = {}

    def visit(node: ast.AST, scope: str, depth: int) -> None:
        if isinstance(node, SCOPES):
            scope += "." + getattr(node, "name", "lambda")
            if isinstance(node, FUNCS):
                functions.add(scope)
            if isinstance(node, ast.ClassDef):
                classes.add(scope)
            depth = 0
        if isinstance(node, LOOPS):
            if depth:
                hits.append(Hit(scope, "nested_iteration", node.lineno))
            if isinstance(node, ast.While):
                visit(node.test, scope, depth + 1)
            else:
                visit(node.iter, scope, depth)
            for item in node.body:
                visit(item, scope, depth + 1)
            for item in node.orelse:
                visit(item, scope, depth)
            return
        if isinstance(node, COMPS):
            if depth or len(node.generators) > 1:
                hits.append(Hit(scope, "nested_iteration", node.lineno))
            for g in node.generators:
                visit(g.iter, scope, depth)
                depth += 1
                for cond in g.ifs:
                    visit(cond, scope, depth)
            if isinstance(node, ast.DictComp):
                visit(node.key, scope, depth)
                if node.value:
                    visit(node.value, scope, depth)
            else:
                visit(node.elt, scope, depth)
            return
        if isinstance(node, ast.Compare) and depth:
            if any(
                isinstance(op, (ast.In, ast.NotIn))
                and isinstance(seq, (ast.List, ast.ListComp))
                for op, seq in zip(node.ops, node.comparators)
            ):
                hits.append(Hit(scope, "linear_membership", node.lineno))
        if isinstance(node, ast.Call):
            kind = call_kind(node)
            if kind:
                direct.setdefault(scope, set()).add(kind)
                if depth or kind == "materialize":
                    hits.append(
                        Hit(
                            scope,
                            kind + ("_in_loop" if depth else "_result"),
                            node.lineno,
                        )
                    )
            f = node.func
            if isinstance(f, ast.Name):
                edges.setdefault(scope, []).append((f.id, False, depth, node.lineno))
            elif isinstance(f, ast.Attribute) and getattr(f.value, "id", "") in (
                "self",
                "cls",
            ):
                edges.setdefault(scope, []).append((f.attr, True, depth, node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, scope, depth)

    visit(root, "module", 0)

    def resolve(scope: str, name: str, method: bool) -> str | None:
        # A receiver belongs to its class. Unqualified calls look in enclosing functions.
        while scope:
            target = scope + "." + name
            if scope in classes:
                if method:
                    return target if target in functions else None
            elif not method and target in functions:
                return target
            scope = scope.rpartition(".")[0]
        return None

    # Propagate effect classes once per caller. Cycles close when no new class is added.
    callers = {}
    loops = []
    for owner, links in edges.items():
        for name, method, depth, line in links:
            dep = resolve(owner, name, method)
            if dep is not None:
                callers.setdefault(dep, set()).add(owner)
                if depth:
                    loops.append((owner, dep, line))
    todo = list(direct)
    while todo:
        dep = todo.pop()
        for owner in callers.get(dep, ()):
            missing = direct[dep] - direct.setdefault(owner, set())
            if missing:
                direct[owner].update(missing)
                todo.append(owner)
    for scope, dep, line in loops:
        for kind in sorted(direct.get(dep, ())):
            hits.append(Hit(scope, "helper_" + kind + "_in_loop", line))
    return hits


def inspect_file(p: Path) -> list[Hit]:
    if not stat.S_ISREG(p.lstat().st_mode):
        raise ValueError
    if p.suffix == ".py":
        with tokenize.open(p) as f:
            return inspect_python(f.read())
    if p.suffix != ".sql":
        raise ValueError
    source = p.read_text(encoding="utf-8")
    hits = []
    for kind, pat in SQL.items():
        pos, line = 0, 1
        for match in re.finditer(pat, source, re.I):
            line += source.count("\n", pos, match.start())
            pos = match.start()
            hits.append(Hit("sql", kind, line))
    return hits


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("file", type=Path)
    cli.add_argument("--before", type=Path)
    args = cli.parse_args()
    try:
        if args.before and args.before.suffix != args.file.suffix:
            raise ValueError
        prior = (
            Counter((h.scope, h.kind) for h in inspect_file(args.before))
            if args.before
            else Counter()
        )
        seen = Counter()
        rows = []
        for scope, kind, line in sorted(inspect_file(args.file), key=lambda h: h.line):
            key = (scope, kind)
            seen[key] += 1
            rows.append(dict(line=line, kind=kind, growth=seen[key] > prior[key]))
        print(json.dumps(dict(hints=rows, removed=sum((prior - seen).values()))))
        return 3 if seen - prior else 0
    except (
        ValueError,
        SyntaxError,
        OSError,
        RecursionError,
        LookupError,
        tokenize.TokenError,
    ):
        print(
            "Incomplete scan. Supply regular Python or SQL files of the same kind.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
