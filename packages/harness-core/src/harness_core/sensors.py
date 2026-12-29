"""Fast architectural AST/static sensors with actionable remediation hints.

Turns recurring engineering prose rules into <100ms mechanical backpressure:
- arch.n_plus_one_loop: DB/HTTP/ORM/LLM/cache I/O inside for/while loops, but not the same question asked until a time limit.
- arch.silent_except: bare or broad except blocks that swallow failures silently.
- arch.raw_thread_equality: comparing one actor ID where an alias may own the work.
- arch.alembic_multi_head: multiple migration heads in touched Alembic directories.
- arch.alembic_untracked_parent: migration chaining onto an untracked parent revision.
- arch.hardcoded_customer_branch: customer/tenant name hardcoding in conditionals.
- arch.hardcoded_model_version: versioned model literals in harness packages.
- arch.broad_git_stage: shared-checkout-destroying git add -A / reset --hard in scripts.
- arch.conflict_marks: the marks of a clash that nobody has solved, in a file of any kind.
- arch.travels_without: a file that also runs on another machine without the rest, and an import that isn't with it (`travels.py`).
- arch.comment: a touched comment without a link, a tool or the map that needs it (`comments.py`, only in a change).

Configurable per workspace via `.harness-sensors.json` (disable specific rules or add
path ignore globs without code edits). Strictly advisory/pre-landing — never a PreToolUse block.
"""

from __future__ import annotations

import ast
import contextlib
import fnmatch
import json
import re
import subprocess
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence, Set
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Final, cast

from harness_core import clash_left, workspace_policy

ALL_RULES: Final[tuple[str, ...]] = (
    "arch.n_plus_one_loop",
    "arch.silent_except",
    "arch.raw_thread_equality",
    "arch.alembic_multi_head",
    "arch.alembic_untracked_parent",
    "arch.hardcoded_customer_branch",
    "arch.hardcoded_model_version",
    "arch.broad_git_stage",
    "arch.conflict_marks",
    "arch.comment",
)

_MODEL_VERSION = re.compile(
    r"(?<![a-z0-9_])(?:(?:chatgpt|gpt|gemini|grok|mai-code|claude(?:-(?!code-)[a-z]+)?)-[0-9]"
    r"|kimi-k[0-9]|o[0-9]+-(?:mini|pro)\b)",
    re.IGNORECASE,
)

_IO_ATTRS: Final[frozenset[str]] = frozenset(
    {
        "execute",
        "executemany",
        "scalar",
        "scalars",
        "fetchall",
        "fetchone",
        "fetchmany",
        "query",
        "commit",
        "flush",
        "bulk_write",
        "find_one",
        "insert_one",
        "update_one",
        "delete_one",
        "publish",
        "produce",
        "execute_activity",
        "start_workflow",
        "urlopen",
    }
)
_IO_HTTP_RECEIVERS: Final[frozenset[str]] = frozenset(
    {"requests", "httpx", "client", "http", "session", "redis", "cache", "s3", "sqs"}
)
_IO_HTTP_METHODS: Final[frozenset[str]] = frozenset(
    {
        "get",
        "post",
        "put",
        "patch",
        "delete",
        "request",
        "send",
        "set",
        "setex",
        "hget",
        "hset",
    }
)
_CLOCKS: Final = frozenset({"monotonic", "perf_counter", "time", "now"})
_WAITS: Final = _CLOCKS | {"sleep", "wait"}
_TENANT_VAR_RE: Final = re.compile(
    r"(?:^|_)(?:tenant|customer|client|subclient|org|organization|company|account)(?:_?(?:id|name|slug|code|key))?$",
    re.I,
)
_IGNORE_TENANT_LITERALS: Final[frozenset[str]] = frozenset(
    {
        "",
        "default",
        "global",
        "system",
        "admin",
        "internal",
        "public",
        "none",
        "null",
        "unknown",
        "test",
    }
)
_BROAD_GIT_RE: Final = re.compile(
    r"\bgit\s+(?:add\s+(?:-A|--all|\.(?:\s|$))|reset\s+--hard|checkout\s+--\s+\.|restore\s+\.(?:\s|$)|clean\s+-[a-zA-Z]*f)"
)
_TS_LOOP_RE: Final = re.compile(r"\b(?:for|while)\s*\(")
_TS_IO_RE: Final = re.compile(
    r"\bawait\s+(?:fetch|axios\.\w+|prisma\.\w+\.\w+|db\.\w+|client\.\w+|redis\.\w+)\s*\("
)
_TS_WAIT_RE: Final = re.compile(
    r"\b(?:setTimeout|sleep|delay|Date\.now|performance\.now)\s*\("
)
_TS_BOUND_RE: Final = re.compile(
    r"\b(?:const|let|var)\s+([^=;]+)=|([\w$]+)\s*(?:[-+*/%|&?]{0,2}=(?![=>])|\+\+|--)"
)


@dataclass(frozen=True)
class AlembicRevision:
    revision: str
    down_revisions: tuple[str, ...]
    path: Path
    untracked: bool = False


@dataclass(frozen=True)
class AlembicGraph:
    folder: Path
    revisions: dict[str, AlembicRevision]
    heads: tuple[str, ...]
    untracked_names: frozenset[str]
    origin_names: frozenset[str]
    origin_ref: str = ""


@dataclass(frozen=True)
class SensorFinding:
    rule: str
    path: str
    line: int
    message: str
    fix: str
    severity: str = "error"  # "error" | "warn"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


CONFIG: Final = ".harness-sensors.json"


@dataclass(frozen=True)
class SensorConfig:
    disabled_rules: frozenset[str] = frozenset()
    ignore_globs: tuple[str, ...] = ()
    check_tests: bool = False

    def without(self, rule: str) -> SensorConfig:
        return replace(self, disabled_rules=self.disabled_rules | {rule})

    def ignores(self, rel: str) -> bool:
        return any(fnmatch.fnmatch(rel, pat) for pat in self.ignore_globs)


CLASH: Final = "arch.conflict_marks"
TRAVELS: Final = "arch.travels_without"


def clash_finding(path: str, line: int) -> SensorFinding:
    return SensorFinding(
        CLASH,
        path,
        line,
        "The marks of a clash that nobody has solved are still in this file.",
        f"Solve it and take the marks out. If they belong there, name the file in ignore_globs of {CONFIG}.",
    )


def load_config(workspace: Path) -> SensorConfig:
    """Load optional per-workspace `.harness-sensors.json` config. Without one that counts, all rules hold."""
    said = workspace_policy.beside(workspace.resolve(), CONFIG)
    if said is None:
        return SensorConfig()
    try:
        raw = json.loads(said.decode())
    except ValueError:
        return SensorConfig()
    if not isinstance(raw, dict):
        return SensorConfig()
    typed = cast(dict[str, Any], raw)
    disabled_raw = typed.get("disabled_rules", [])
    disabled: frozenset[str] = (
        frozenset(str(r) for r in cast(list[Any], disabled_raw) if isinstance(r, str))
        if isinstance(disabled_raw, list)
        else frozenset()
    )
    ignore_raw = typed.get("ignore_globs", [])
    ignores: tuple[str, ...] = (
        tuple(str(g) for g in cast(list[Any], ignore_raw) if isinstance(g, str))
        if isinstance(ignore_raw, list)
        else ()
    )
    check_tests = bool(typed.get("check_tests", False))
    return SensorConfig(
        disabled_rules=disabled,
        ignore_globs=ignores,
        check_tests=check_tests,
    )


def _is_test_path(rel: str) -> bool:
    parts = rel.lower().split("/")
    name = parts[-1]
    return (
        "tests" in parts
        or "__tests__" in parts
        or name.startswith("test_")
        or name.endswith(
            (
                "_test.py",
                ".test.ts",
                ".test.tsx",
                ".test.js",
                ".test.mjs",
                ".spec.ts",
                ".spec.tsx",
            )
        )
    )


def _has_inline_allow(
    lines: Sequence[str], lineno: int, marker: str, *, require_reason: bool = False
) -> bool:
    for idx in (lineno - 1, lineno - 2):
        if 0 <= idx < len(lines) and marker in lines[idx]:
            if not require_reason or re.search(
                r"#\s*" + re.escape(marker) + r"\s+\S", lines[idx]
            ):
                return True
    return False


def _is_io_call(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute):
        attr = func.attr
        if attr in _IO_ATTRS:
            return f".{attr}()"
        if attr in _IO_HTTP_METHODS and isinstance(func.value, ast.Name):
            if func.value.id.lower() in _IO_HTTP_RECEIVERS:
                return f"{func.value.id}.{attr}()"
    return None


def _names(node: ast.AST, how: type[ast.expr_context]) -> Counter[str]:
    names = (n for n in ast.walk(node) if isinstance(n, ast.Name))
    return Counter(n.id for n in names if isinstance(n.ctx, how))


def _called(node: ast.AST) -> list[ast.Call]:
    return [n for n in ast.walk(node) if isinstance(n, ast.Call)]


def _by_the_clock(value: ast.expr) -> bool:
    called = {_compare_names(call.func) for call in _called(value)}
    return bool(called & _CLOCKS) and called <= _CLOCKS | {"int", "max", "min", "round"}


def _asked_again(loop: ast.For | ast.AsyncFor | ast.While) -> Set[ast.Call]:
    """The calls of a loop that ask the same thing in each round, until it is there or the time is over.

    Such a loop waits, and nothing that it gives them changes from round to round but the time left.
    """
    calls = _called(loop)
    over_rows = not isinstance(loop, ast.While) and not (
        isinstance(loop.iter, ast.Call)
        and _compare_names(loop.iter.func) in {"range", "count"}
    )
    if over_rows or not any(_compare_names(call.func) in _WAITS for call in calls):
        return frozenset()
    timed = Counter(
        target.id
        for n in ast.walk(loop)
        if isinstance(n, (ast.Assign, ast.NamedExpr)) and _by_the_clock(n.value)
        for target in (n.targets if isinstance(n, ast.Assign) else [n.target])
        if isinstance(target, ast.Name)
    )
    moving = (_names(loop, ast.Store) - timed).keys()
    again = {c for c in calls if _compare_names(c.func) not in {"commit", "flush"}}
    for call in calls:
        given = ast.Tuple([*call.args, *(word.value for word in call.keywords)])
        if moving & (_names(given, ast.Load).keys() - _names(given, ast.Store).keys()):
            again -= {call, *_called(call.func)}
    return again


def _is_silent_body(body: Sequence[ast.stmt]) -> bool:
    if not body:
        return True
    for stmt in body:
        if isinstance(stmt, (ast.Pass, ast.Continue)):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            if stmt.value.value is Ellipsis or isinstance(stmt.value.value, str):
                continue
        if isinstance(stmt, ast.Return) and (
            stmt.value is None
            or (isinstance(stmt.value, ast.Constant) and stmt.value.value is None)
        ):
            continue
        return False
    return True


def _is_broad_handler(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    if isinstance(handler.type, ast.Name) and handler.type.id in (
        "Exception",
        "BaseException",
    ):
        return True
    if isinstance(handler.type, ast.Tuple):
        return any(
            isinstance(elt, ast.Name) and elt.id in ("Exception", "BaseException")
            for elt in handler.type.elts
        )
    return False


def _compare_names(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _raw_actor_id(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id == "self_thread"
    if not isinstance(expr, ast.Attribute) or expr.attr != "thread_id":
        return False
    receiver = expr.value
    if isinstance(receiver, ast.Call):
        return _compare_names(receiver.func) == "current_actor"
    return _compare_names(receiver) == "actor"


def _scan_python(
    rel: str,
    text: str,
    cfg: SensorConfig,
) -> list[SensorFinding]:
    findings: list[SensorFinding] = []
    lines = text.splitlines()
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError:
        return findings

    in_test = _is_test_path(rel)
    check_model = (
        "arch.hardcoded_model_version" not in cfg.disabled_rules
        and not in_test
        and not {"docs", "evals", ".harness-evals"}.intersection(rel.lower().split("/"))
        and re.search(r"(?:^|/)src/harness_[a-z0-9_]+/", rel) is not None
    )
    check_n1 = "arch.n_plus_one_loop" not in cfg.disabled_rules and (
        cfg.check_tests or not in_test
    )
    check_silent = "arch.silent_except" not in cfg.disabled_rules and (
        cfg.check_tests or not in_test
    )
    check_tenant = "arch.hardcoded_customer_branch" not in cfg.disabled_rules and (
        cfg.check_tests or not in_test
    )
    check_thread = "arch.raw_thread_equality" not in cfg.disabled_rules and (
        cfg.check_tests or not in_test
    )

    class Visitor(ast.NodeVisitor):
        diagnostic = False

        def __init__(self) -> None:
            self.loops: list[Set[ast.Call]] = []
            self.reported_loop_lines: set[int] = set()
            self.reported_model_lines: set[int] = set()

        def visit_Expr(self, node: ast.Expr) -> None:
            if not isinstance(node.value, ast.Constant):
                self.generic_visit(node)

        def visit_Constant(self, node: ast.Constant) -> None:
            if (
                check_model
                and isinstance(node.value, str)
                and node.lineno not in self.reported_model_lines
                and _MODEL_VERSION.search(node.value)
            ):
                self.reported_model_lines.add(node.lineno)
                findings.append(
                    SensorFinding(
                        rule="arch.hardcoded_model_version",
                        path=rel,
                        line=node.lineno,
                        message="A fixed model version in harness code can outlive its provider catalog.",
                        fix="Use harness roster to choose a provider line or default. Keep deliberate pins in workspace policy.",
                    )
                )

        def _visit_loop(self, node: ast.For | ast.AsyncFor | ast.While) -> None:
            if not isinstance(node, ast.While):
                self.visit(node.iter)
                self.visit(node.target)
            self.loops.append(_asked_again(node))
            if isinstance(node, ast.While):
                self.visit(node.test)
            for part in (*node.body, *node.orelse):
                self.visit(part)
            self.loops.pop()

        visit_For = visit_AsyncFor = visit_While = _visit_loop

        def _visit_comp(
            self,
            generators: Sequence[ast.comprehension],
            inner: Sequence[ast.AST | None],
        ) -> None:
            for gen in generators:
                self.visit(gen.iter)
                self.visit(gen.target)
                self.loops.append(frozenset())
                for cond in gen.ifs:
                    self.visit(cond)
            for node in inner:
                if node is not None:
                    self.visit(node)
            del self.loops[len(self.loops) - len(generators) :]

        def visit_ListComp(self, node: ast.ListComp) -> None:
            self._visit_comp(node.generators, (node.elt,))

        def visit_SetComp(self, node: ast.SetComp) -> None:
            self._visit_comp(node.generators, (node.elt,))

        def visit_DictComp(self, node: ast.DictComp) -> None:
            self._visit_comp(node.generators, (node.key, node.value))

        def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
            self._visit_comp(node.generators, (node.elt,))

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            prev, self.loops = self.loops, []
            self.generic_visit(node)
            self.loops = prev

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            prev, self.loops = self.loops, []
            self.generic_visit(node)
            self.loops = prev

        def visit_Call(self, node: ast.Call) -> None:
            if check_n1 and any(node not in again for again in self.loops):
                io_name = _is_io_call(node)
                if (
                    io_name is not None
                    and node.lineno not in self.reported_loop_lines
                    and not _has_inline_allow(
                        lines, node.lineno, "harness: allow-loop-io"
                    )
                ):
                    self.reported_loop_lines.add(node.lineno)
                    findings.append(
                        SensorFinding(
                            rule="arch.n_plus_one_loop",
                            path=rel,
                            line=node.lineno,
                            message=f"Potential N+1 / per-item I/O call ({io_name}) inside a loop.",
                            fix=(
                                "Replace per-item calls with one set-based query or batch call "
                                "(IN / ANY / json_each / mget / bulk). If this is a bounded batch loop, "
                                "annotate with '# harness: allow-loop-io <reason>'."
                            ),
                        )
                    )
            previous = self.diagnostic
            func = node.func
            if (isinstance(func, ast.Name) and func.id == "print") or (
                isinstance(func, ast.Attribute)
                and _compare_names(func.value) in {"logger", "logging", "log"}
                and func.attr
                in {"debug", "info", "warning", "error", "exception", "critical"}
            ):
                self.diagnostic = True
            self.generic_visit(node)
            self.diagnostic = previous

        def visit_Compare(self, node: ast.Compare) -> None:
            if check_thread and not self.diagnostic:
                left = node.left
                for op, right in zip(node.ops, node.comparators, strict=True):
                    if isinstance(op, (ast.Eq, ast.NotEq)) and (
                        _raw_actor_id(left) or _raw_actor_id(right)
                    ):
                        line = left.lineno
                        if not _has_inline_allow(
                            lines,
                            line,
                            "harness: allow-raw-thread-equality",
                            require_reason=True,
                        ):
                            findings.append(
                                SensorFinding(
                                    rule="arch.raw_thread_equality",
                                    path=rel,
                                    line=line,
                                    message="A single thread ID can miss another ID of the same actor.",
                                    fix="Use radar.owns_thread or radar.actor_ids for ownership or independence. "
                                    "For exact attribution, annotate '# harness: allow-raw-thread-equality <reason>'.",
                                )
                            )
                        break
                    left = right
            self.generic_visit(node)

        def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
            if (
                check_silent
                and _is_broad_handler(node)
                and _is_silent_body(node.body)
                and not _has_inline_allow(
                    lines, node.lineno, "harness: allow-silent-except"
                )
            ):
                findings.append(
                    SensorFinding(
                        rule="arch.silent_except",
                        path=rel,
                        line=node.lineno,
                        message="Broad except block silently swallows failures.",
                        fix=(
                            "Catch a specific exception and log/classify or re-raise it. "
                            "For intentional best-effort cleanup, annotate with "
                            "'# harness: allow-silent-except <reason>'."
                        ),
                    )
                )
            self.generic_visit(node)

        def visit_If(self, node: ast.If) -> None:
            if check_tenant and isinstance(node.test, ast.Compare):
                cmp = node.test
                if len(cmp.ops) == 1 and isinstance(
                    cmp.ops[0], (ast.Eq, ast.NotEq, ast.In)
                ):
                    lhs_name = _compare_names(cmp.left)
                    if lhs_name and _TENANT_VAR_RE.search(lhs_name):
                        rhs = cmp.comparators[0]
                        literals: list[str] = []
                        if isinstance(rhs, ast.Constant) and isinstance(rhs.value, str):
                            literals.append(rhs.value)
                        elif isinstance(rhs, (ast.Tuple, ast.List, ast.Set)):
                            for elt in rhs.elts:
                                if isinstance(elt, ast.Constant) and isinstance(
                                    elt.value, str
                                ):
                                    literals.append(elt.value)
                        suspicious = [
                            lit
                            for lit in literals
                            if lit.strip().lower() not in _IGNORE_TENANT_LITERALS
                        ]
                        if suspicious and not _has_inline_allow(
                            lines, node.lineno, "harness: allow-tenant-branch"
                        ):
                            findings.append(
                                SensorFinding(
                                    rule="arch.hardcoded_customer_branch",
                                    path=rel,
                                    line=node.lineno,
                                    message=f"Hardcoded customer/tenant comparison on '{lhs_name}'.",
                                    fix=(
                                        "Replace customer-specific branches with a validated, "
                                        "database-backed setting applied through shared code in its scope."
                                    ),
                                )
                            )
            self.generic_visit(node)

    Visitor().visit(tree)
    return findings


def _ts_from(lines: Sequence[str], line: int, column: int) -> str:
    return "\n".join([lines[line - 1][column:], *lines[line:]])


def _ts_moving(rest: str) -> set[str] | None:
    """What changes from round to round in a loop that waits. None for one over rows, or that doesn't wait."""
    deep = end = 0
    for end, sign in enumerate(rest, 1):
        deep += (sign == "{") - (sign == "}")
        if sign == "}" and not deep:
            break
    whole = rest[:end]
    over_rows = re.search(r"\s(?:of|in)\s", whole.partition("{")[0])
    if over_rows or not _TS_WAIT_RE.search(whole):
        return None
    bound = " ".join(made or again for made, again in _TS_BOUND_RE.findall(whole))
    return {*re.findall(r"[\w$]+", bound)}


def _scan_ts_js(rel: str, text: str, cfg: SensorConfig) -> list[SensorFinding]:
    findings: list[SensorFinding] = []
    if "arch.n_plus_one_loop" in cfg.disabled_rules or (
        not cfg.check_tests and _is_test_path(rel)
    ):
        return findings
    lines = text.splitlines()
    loop_braces: list[tuple[int, int, int]] = []
    depth = 0
    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith("//"):
            continue
        if loop := _TS_LOOP_RE.search(line):
            loop_braces.append((depth, idx, loop.start()))
        if loop_braces and (asked := _TS_IO_RE.search(line)):
            call = _ts_from(lines, idx, asked.start()).partition(";")[0]
            given = {*re.findall(r"[\w$]+", call)}
            loops = [_ts_moving(_ts_from(lines, *at)) for _, *at in loop_braces]
            if any(
                moving is None or moving & given for moving in loops
            ) and not _has_inline_allow(lines, idx, "harness: allow-loop-io"):
                findings.append(
                    SensorFinding(
                        rule="arch.n_plus_one_loop",
                        path=rel,
                        line=idx,
                        message="Awaited network/DB I/O call inside a loop.",
                        fix=(
                            "Batch the operation (bulk endpoint / Promise.all with bounded concurrency / "
                            "set-based query), or annotate with '// harness: allow-loop-io <reason>'."
                        ),
                    )
                )
        depth += line.count("{") - line.count("}")
        while loop_braces and depth <= loop_braces[-1][0]:
            loop_braces.pop()
    return findings


def _scan_shell(rel: str, text: str, cfg: SensorConfig) -> list[SensorFinding]:
    if "arch.broad_git_stage" in cfg.disabled_rules or (
        not cfg.check_tests and _is_test_path(rel)
    ):
        return []
    findings: list[SensorFinding] = []
    lines = text.splitlines()
    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if _BROAD_GIT_RE.search(line) and not _has_inline_allow(
            lines, idx, "harness: allow-broad-git"
        ):
            findings.append(
                SensorFinding(
                    rule="arch.broad_git_stage",
                    path=rel,
                    line=idx,
                    message="Broad git command risks sweeping up or discarding neighbor work in a shared checkout.",
                    fix=(
                        "Use path-scoped git commands ('git add -- <paths>'). "
                        "For isolated temp repos, annotate with '# harness: allow-broad-git <reason>'."
                    ),
                )
            )
    return findings


MIGRATION_FOLDERS: Final = (("alembic", "versions"), ("migrations", "versions"))


def migration_folder(path: str) -> str:
    """The folder of an Alembic migration by its path, or nothing if it is no migration."""
    folder, _, name = path.rpartition("/")
    if not name.endswith(".py") or name == "__init__.py":
        return ""
    return folder if tuple(folder.split("/")[-2:]) in MIGRATION_FOLDERS else ""


ALEMBIC_NAMES: Final = ("revision", "down_revision")


def alembic_name(node: ast.stmt) -> str:
    """What a statement gives a value to, where that is one plain name."""
    targets = node.targets if isinstance(node, ast.Assign) else []
    targets = [node.target] if isinstance(node, ast.AnnAssign) else targets
    only = targets[0] if len(targets) == 1 else None
    return only.id if isinstance(only, ast.Name) else ""


def alembic_header(tree: ast.Module) -> tuple[str | None, tuple[str, ...], str]:
    """Revision and parents as an Alembic migration names them, and what of it cannot be read.

    A parent that is computed looks like no parent otherwise, and that is another thing.
    """
    rev: str | None = None
    downs: tuple[str, ...] = ()
    unread = dict.fromkeys(ALEMBIC_NAMES, "")
    for node in tree.body:
        name = alembic_name(node)
        value = getattr(node, "value", None)
        if name not in unread or value is None:
            continue
        several = isinstance(value, (ast.Tuple, ast.List))
        parts = value.elts if several else [value]
        values = [p.value for p in parts if isinstance(p, ast.Constant)]
        plain = [text for text in values if isinstance(text, str | None)]
        texts = [text.strip() for text in plain if text]
        unread[name] = ""
        if name == "revision":
            rev = texts[0] if texts and not several else rev
            unread[name] = "" if texts else "its number is computed or no text"
            continue
        if len(plain) < len(parts):
            unread[name] = "its parent is computed or no text"
        if texts or several:
            downs = tuple(filter(None, texts))
    return rev, downs, unread["revision"] or unread["down_revision"]


def parse_alembic_source(
    text: str, filename: str = "<migration>"
) -> tuple[str | None, tuple[str, ...]]:
    """Extract (revision, down_revisions) from an Alembic migration file using Python AST."""
    try:
        tree = ast.parse(text, filename=filename)
    except SyntaxError:
        return None, ()
    return alembic_header(tree)[:2]


type Headers = Mapping[str, tuple[str, tuple[str, ...]]]
"""Revision and parents of migrations, by the blob that Git has of them."""
type KnownHeaders = Callable[[Path, Collection[str]], Headers]
"""What somebody has read of these blobs in this folder. One that is not in the answer is read here."""


def _git_names(
    folder: Path,
) -> tuple[frozenset[str], frozenset[str], str, dict[str, str]]:
    """Return (untracked_basenames, origin_basenames, origin_ref, blobs) for an Alembic folder.

    `blobs` has the files in it that are on disk as they are in the index.
    """
    # Hooks load this module alone, so it takes nothing else along at the top.
    from harness_core.leak.repository import offline

    try:
        top_proc = subprocess.run(
            ["git", "-C", str(folder), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=3,
            env=offline(),
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return frozenset(), frozenset(), "", {}
    if top_proc.returncode != 0:
        return frozenset(), frozenset(), "", {}
    repo_root = Path(top_proc.stdout.strip()).resolve()
    try:
        rel_dir = folder.resolve().relative_to(repo_root).as_posix()
    except ValueError:
        return frozenset(), frozenset(), "", {}
    untracked: set[str] = set()
    blobs: dict[str, str] = {}
    changed: set[str] = set()
    try:
        uproc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "ls-files",
                # Each file with a letter: H is on disk as in the index. With -v one that Git was told not to look at has
                # a small letter, so it is none of those.
                *("-v", "-z", "--stage", "--cached", "--modified"),
                "--others",
                "--exclude-standard",
                "--",
                rel_dir,
            ],
            capture_output=True,
            text=True,
            errors="surrogateescape",
            timeout=3,
            env=offline(),
            check=False,
        )
        if uproc.returncode == 0:
            for entry in filter(None, uproc.stdout.split("\0")):
                about, _, path = entry.partition("\t")
                if about.startswith("? "):
                    untracked.add(entry[2:].rpartition("/")[2])
                    continue
                letter, _, oid, stage = about.split(" ")
                name = path.removeprefix(rel_dir + "/")
                if letter == "H" and stage == "0":
                    blobs[name] = oid
                else:
                    changed.add(name)
    except OSError, subprocess.SubprocessError:
        pass
    for name in changed:
        blobs.pop(name, None)
    origin_names: set[str] = set()
    origin_ref = ""
    if untracked:
        for ref in ("origin/qa", "origin/main", "origin/master"):
            try:
                ocheck = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo_root),
                        "rev-parse",
                        "--verify",
                        "--quiet",
                        ref,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    env=offline(),
                    check=False,
                )
                if ocheck.returncode != 0:
                    continue
                origin_ref = ref
                ls = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo_root),
                        "ls-tree",
                        "--name-only",
                        ref,
                        "--",
                        f"{rel_dir}/",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    env=offline(),
                    check=False,
                )
                if ls.returncode == 0:
                    for line in ls.stdout.splitlines():
                        name = Path(line.strip()).name
                        if name:
                            origin_names.add(name)
                break
            except OSError, subprocess.SubprocessError:
                continue
    return frozenset(untracked), frozenset(origin_names), origin_ref, blobs


def parse_alembic_dir(folder: Path, known: KnownHeaders | None = None) -> AlembicGraph:
    """Parse an entire Alembic versions directory via Python AST (accurate multi-line & typed headers).

    There can be hundreds of files, and mostly one of them is new. `known` may answer for the others.
    """
    revs: dict[str, AlembicRevision] = {}
    referenced: set[str] = set()
    if not folder.is_dir():
        return AlembicGraph(folder, revs, (), frozenset(), frozenset(), "")
    untracked, origin_names, origin_ref, blobs = _git_names(folder)
    read: Headers = known(folder, blobs.values()) if known and blobs else {}
    for py in sorted(folder.glob("*.py")):
        if py.name == "__init__.py":
            continue
        if header := read.get(blobs.get(py.name, "")):
            rev, downs = header
        else:
            try:
                text = py.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rev, downs = parse_alembic_source(text, filename=py.name)
        if not rev:
            continue
        revs[rev] = AlembicRevision(
            revision=rev,
            down_revisions=downs,
            path=py,
            untracked=py.name in untracked,
        )
        referenced.update(downs)
    heads = tuple(sorted(set(revs) - referenced))
    return AlembicGraph(
        folder=folder,
        revisions=revs,
        heads=heads,
        untracked_names=untracked,
        origin_names=origin_names,
        origin_ref=origin_ref,
    )


def scan_alembic_dirs(
    workspace: Path,
    migration_dirs: set[Path],
    *,
    touched_files: Sequence[str] = (),
    advisory: bool = False,
    config: SensorConfig | None = None,
    known: KnownHeaders | None = None,
) -> list[SensorFinding]:
    """Scan Alembic directories for multi-head forks and untracked parent chaining."""
    ws = workspace.resolve()
    cfg = load_config(ws) if config is None else config
    check_multi = "arch.alembic_multi_head" not in cfg.disabled_rules
    check_untracked = "arch.alembic_untracked_parent" not in cfg.disabled_rules
    if not check_multi and not check_untracked:
        return []
    # A session can cover several repositories with the same filenames. An explicit check keeps its usual targets.
    targets: dict[Path | None, set[str]] = {}
    for name in touched_files:
        path = ws / name
        targets.setdefault(path.parent if advisory else None, set()).add(path.name)
    findings: list[SensorFinding] = []
    for folder in sorted(migration_dirs):
        touched_set = targets.get(folder if advisory else None, set())
        if (advisory and not touched_set) or not folder.is_dir():
            continue
        graph = parse_alembic_dir(folder, known)
        try:
            rel_dir = folder.resolve().relative_to(ws).as_posix()
        except ValueError:
            rel_dir = str(folder)
        # A session hears about a split only if one of its edits is at an end. Verification still checks the whole graph.
        if (
            check_multi
            and len(graph.heads) > 1
            and (
                not advisory
                or any(graph.revisions[h].path.name in touched_set for h in graph.heads)
            )
        ):
            labeled = [
                f"{h}[untracked]" if graph.revisions[h].untracked else h
                for h in graph.heads[:6]
            ]
            findings.append(
                SensorFinding(
                    rule="arch.alembic_multi_head",
                    path=rel_dir,
                    line=1,
                    message=f"Multiple Alembic migration heads detected ({len(graph.heads)}: {', '.join(labeled)}).",
                    fix=(
                        "Do not rewrite another thread's migration silently; coordinate with the lead "
                        "or allocate a linear slot via 'harness migration next' / land in an isolated worktree."
                    ),
                )
            )
        if check_untracked and graph.untracked_names:
            for rev_obj in sorted(graph.revisions.values(), key=lambda r: r.path.name):
                if touched_set and rev_obj.path.name not in touched_set:
                    continue
                for parent_rev in rev_obj.down_revisions:
                    parent_obj = graph.revisions.get(parent_rev)
                    if parent_obj is None or not parent_obj.untracked:
                        continue
                    # If the parent is in the same target set being landed together, or already exists
                    # on origin/qa / origin/main (local branch just behind origin), do not flag as cross-track coupling.
                    if (
                        parent_obj.path.name in touched_set
                        or parent_obj.path.name in graph.origin_names
                    ):
                        continue
                    try:
                        rel_path = rev_obj.path.resolve().relative_to(ws).as_posix()
                    except ValueError:
                        rel_path = str(rev_obj.path)
                    findings.append(
                        SensorFinding(
                            rule="arch.alembic_untracked_parent",
                            path=rel_path,
                            line=1,
                            message=(
                                f"Migration '{rev_obj.revision}' chains down_revision onto untracked "
                                f"migration '{parent_rev}' ({parent_obj.path.name}) not present on local HEAD or {graph.origin_ref or 'origin'}."
                            ),
                            fix=(
                                "Chain onto a committed linear head (or allocate via 'harness migration next') "
                                "so landing this slice independently cannot break 'alembic upgrade head'."
                            ),
                        )
                    )
    return findings


def scan_paths(
    workspace: Path,
    rel_paths: Sequence[str],
    *,
    config: SensorConfig | None = None,
    known: KnownHeaders | None = None,
) -> list[SensorFinding]:
    """Run all enabled architectural sensors on the specified workspace-relative paths. A file that can't be read is passed
    over."""
    ws = workspace.resolve()
    cfg = load_config(ws) if config is None else config
    findings: list[SensorFinding] = []
    alembic_dirs: set[Path] = set()
    touched_migrations: list[str] = []

    for rel in sorted(set(rel_paths)):
        if cfg.ignores(rel):
            continue
        full = ws / rel
        if not full.is_file() or full.is_symlink():
            continue
        parts = rel.split("/")
        if (
            len(parts) >= 3
            and parts[-2] == "versions"
            and parts[-3] in ("alembic", "migrations")
        ):
            alembic_dirs.add(full.parent)
            touched_migrations.append(rel)
        if CLASH not in cfg.disabled_rules:
            with contextlib.suppress(OSError):
                left = clash_left.clashes(full.read_bytes())
                findings.extend(clash_finding(rel, line) for line, _ in left)
        suffix = full.suffix.lower()
        if suffix not in (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".sh", ".bash"):
            continue
        try:
            text = full.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if suffix == ".py":
            findings.extend(_scan_python(rel, text, cfg))
        elif suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs"):
            findings.extend(_scan_ts_js(rel, text, cfg))
        elif suffix in (".sh", ".bash"):
            findings.extend(_scan_shell(rel, text, cfg))

    if alembic_dirs:
        findings.extend(
            scan_alembic_dirs(
                ws,
                alembic_dirs,
                touched_files=touched_migrations,
                config=cfg,
                known=known,
            )
        )

    if TRAVELS not in cfg.disabled_rules:
        from harness_core import travels

        findings += [
            SensorFinding(
                TRAVELS,
                gap.path,
                gap.line,
                gap.says,
                f"Add it to the list that [travels] in {travels.SETTINGS} names. If this line never runs there, it goes into the function that needs it, and why into [travels.stays].",
            )
            for gap in travels.gaps(ws, {*rel_paths})
        ]

    return sorted(findings, key=lambda f: (f.path, f.line, f.rule))
