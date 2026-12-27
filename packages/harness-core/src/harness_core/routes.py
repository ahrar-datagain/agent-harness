"""Zero-boot pure AST route & prefix resolver (`harness routes`).

Resolves exact mounted HTTP/WebSocket/page endpoints without importing target code,
booting an app, or requiring a virtualenv/database (<150ms on large repos):
- Python FastAPI / Starlette: parses `FastAPI()`, `APIRouter(prefix=...)`, module
  constants / Settings defaults, imports (absolute & relative), and recursive
  `include_router(target, prefix=...)` chains to emit exact fully-mounted paths.
- Next.js App Router (`app/**/route.ts(x)` & `page.ts(x)`) + Express/Hono routes.
- Supports both working-tree scanning AND `--ref <git-sha>` mode via batched
  `git ls-tree` + `git cat-file --batch` (O(1) subprocesses).
"""

from __future__ import annotations

import ast
import difflib
import os
import re
import subprocess
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from operator import itemgetter
from pathlib import Path
from typing import Any, Final, cast

from harness_core import radar
from harness_core.errors import HarnessError
from harness_core.leak.repository import git, offline

_SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".next",
        ".turbo",
        "coverage",
        "alembic",
        "migrations",
        "tests",
        "test",
        "__tests__",
    }
)
_HTTP_METHODS: Final[frozenset[str]] = frozenset(
    {"get", "post", "put", "patch", "delete", "options", "head", "trace"}
)
_ALL_ROUTE_DECORATORS: Final[frozenset[str]] = _HTTP_METHODS | frozenset(
    {"api_route", "websocket"}
)
_PY_FAST_BYTES: Final[tuple[bytes, ...]] = (
    b"APIRouter",
    b"FastAPI",
    b"include_router",
    b"BaseSettings",
)
_PY_DECORATOR_RE: Final = re.compile(
    r"@\w+\.(?:get|post|put|patch|delete|options|head|trace|api_route|websocket)\s*\("
)
_PY_DECORATOR_BYTES_RE: Final = re.compile(
    rb"@\w+\.(?:get|post|put|patch|delete|options|head|trace|api_route|websocket)\s*\("
)
_PY_FAST_TOKENS: Final[tuple[str, ...]] = (
    "APIRouter",
    "FastAPI",
    "include_router",
    "BaseSettings",
)
_DI_CALL_NAMES: Final[frozenset[str]] = frozenset({"Depends", "Security"})
_SKIP_PARAM_NAMES: Final[frozenset[str]] = frozenset(
    {"self", "cls", "request", "response", "background_tasks", "bg_tasks"}
)
_NEXT_HANDLER_RE: Final = re.compile(
    r"^\s*export\s+(?:async\s+)?(?:function|const|let)\s+(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b"
)
_NEXT_PAGE_FN_RE: Final = re.compile(
    r"^\s*export\s+default\s+(?:async\s+)?function\s+([A-Za-z_][A-Za-z0-9_]*)?"
)
_EXPRESS_ROUTE_RE: Final = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)\.(get|post|put|patch|delete|options|head|all)\s*\(\s*(['\"`])([^'\"`]*)\3"
)
_EXPRESS_MOUNT_RE: Final = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)\.(?:use|route)\s*\(\s*(['\"`])([^'\"`]+)\2\s*,\s*([A-Za-z_][A-Za-z0-9_.]*)"
)
_PRIMITIVE_TYPES: Final[frozenset[str]] = frozenset(
    {
        "str",
        "int",
        "float",
        "bool",
        "bytes",
        "None",
        "Any",
        "object",
        "dict",
        "list",
        "set",
        "tuple",
        "UUID",
        "Decimal",
        "date",
        "datetime",
        "time",
        "UploadFile",
        "File",
        "Form",
        "Query",
        "Path",
        "Header",
        "Cookie",
    }
)
_TS_INTERFACE_RE: Final = re.compile(
    r"(?:export\s+)?(?:interface|type)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:=\s*)?\{([^}]{0,4000})\}",
    re.S,
)
_TS_FIELD_RE: Final = re.compile(
    r"^\s*(?:readonly\s+)?([A-Za-z_][A-Za-z0-9_]*)(\?)?\s*:\s*([^;,\n]+)"
)
_FE_API_CALL_RE: Final = re.compile(
    r"""(?:\b(?:fetch|apiFetch|apiRequest|request|client|api|axios|http)\s*(?:\.\s*(get|post|put|patch|delete|request)\s*)?\(\s*|\bpath\s*:\s*)(['"`])(\/(?:api\/)?[A-Za-z0-9_./:${}?=&%-]+)\2"""
)
_FE_API_PREFIX_RE: Final = re.compile(
    r"""(['"`])(/api/v[0-9]+/[A-Za-z0-9_./:${}?=&%-]+)\1"""
)
# A file often says its address once and puts the rest behind it: `${BASE}/runs/${id}`.
_FE_BASE_RE: Final = re.compile(
    r"""^(?:export )?const (\w+)(?:: string)? =\s+["'`](/api/[^"'`$]*)["'`]""", re.M
)
_FETCH_METHOD_OPT_RE: Final = re.compile(
    r"""\bmethod\s*:\s*['"](GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)['"]""",
    re.I,
)
_TS_EXPRESS_REQ_RES_RE: Final = re.compile(
    r"""(?:Request\s*<[^>]*,\s*[^>]*,\s*([A-Z][A-Za-z0-9_]*)\s*[,>]|(?:req|body|payload)\s*:\s*([A-Z][A-Za-z0-9_]*)\b)"""
)
_TS_RETURN_MODEL_RE: Final = re.compile(
    r"""(?:NextResponse|Response)\s*<\s*([A-Z][A-Za-z0-9_]*)\s*>|Promise\s*<\s*(?:NextResponse\s*<\s*)?([A-Z][A-Za-z0-9_]*)\s*>"""
)
_SCHEMA_CLASS_HINT_BYTES: Final[tuple[bytes, ...]] = (
    b"BaseModel",
    b"TypedDict",
    b"@dataclass",
    b"dataclass(",
    b"SQLModel",
)


@dataclass(frozen=True)
class RouteEntry:
    method: str
    path: str
    handler: str
    params: tuple[str, ...]
    file: str
    line: int
    repo: str
    framework: str
    mounted: bool = True
    request_model: str = ""
    response_model: str = ""
    request_schema: dict[str, Any] | None = None
    response_schema: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if not self.request_model:
            d.pop("request_model", None)
        if not self.response_model:
            d.pop("response_model", None)
        if self.request_schema is None:
            d.pop("request_schema", None)
        if self.response_schema is None:
            d.pop("response_schema", None)
        return d


@dataclass
class _PyRouteDef:
    router_var: str
    methods: tuple[str, ...]
    subpath: str
    handler: str
    params: tuple[str, ...]
    file: str
    line: int
    request_model: str = ""
    response_model: str = ""


@dataclass
class _PySchemaField:
    name: str
    type: str
    required: bool
    default: str = ""
    ref_models: tuple[str, ...] = ()


@dataclass
class _PySchemaDef:
    name: str
    module: str
    file: str
    line: int
    bases: tuple[str, ...]
    fields: tuple[_PySchemaField, ...]


@dataclass
class _PyInclude:
    parent_var: str
    target_module: str
    target_var: str
    prefix: str


@dataclass
class _PyModuleInfo:
    module: str
    rel_path: str
    constants: dict[str, str]
    settings_attrs: dict[str, str]
    routers: dict[str, str]  # var_name -> router own prefix
    apps: set[str]  # FastAPI() app var names
    imports: dict[str, tuple[str, str]]  # alias -> (module_name, attr_or_empty)
    routes: list[_PyRouteDef]
    includes: list[_PyInclude]


def _join_paths(*parts: str) -> str:
    cleaned: list[str] = []
    for raw in parts:
        p = raw.strip()
        if not p:
            continue
        p = p.strip("/")
        if p:
            cleaned.append(p)
    if not cleaned:
        return "/"
    return "/" + "/".join(cleaned)


def _path_to_module(rel_path: str) -> str:
    p = rel_path.replace("\\", "/")
    if p.endswith("/__init__.py"):
        p = p[: -len("/__init__.py")]
    elif p.endswith(".py"):
        p = p[: -len(".py")]
    return ".".join(part for part in p.split("/") if part)


def _resolve_relative_module(
    current_mod: str, is_pkg: bool, level: int, mod: str | None
) -> str:
    if level <= 0:
        return mod or ""
    parts = current_mod.split(".") if current_mod else []
    base = parts if is_pkg else parts[:-1]
    trim = level - 1
    if trim > len(base):
        base = []
    elif trim > 0:
        base = base[:-trim]
    if mod:
        return ".".join([*base, *mod.split(".")])
    return ".".join(base)


def _eval_str_expr(
    node: ast.expr | None,
    constants: Mapping[str, str],
    all_settings: Mapping[str, str],
) -> str | None:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, ast.Attribute):
        # e.g. settings.API_V1_STR or config.API_PREFIX
        if node.attr in all_settings:
            return all_settings[node.attr]
        key = (
            f"{node.value.id}.{node.attr}"
            if isinstance(node.value, ast.Name)
            else node.attr
        )
        return constants.get(key) or constants.get(node.attr)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_str_expr(node.left, constants, all_settings)
        right = _eval_str_expr(node.right, constants, all_settings)
        if left is not None and right is not None:
            return left + right
    if isinstance(node, ast.JoinedStr):
        chunks: list[str] = []
        for val in node.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                chunks.append(val.value)
            elif isinstance(val, ast.FormattedValue):
                piece = _eval_str_expr(val.value, constants, all_settings)
                if piece is None:
                    return None
                chunks.append(piece)
            else:
                return None
        return "".join(chunks)
    return None


def _call_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _is_di_default(default: ast.expr | None) -> bool:
    if default is None:
        return False
    if isinstance(default, ast.Call) and _call_name(default.func) in _DI_CALL_NAMES:
        return True
    return False


def _is_di_annotation(ann: ast.expr | None) -> bool:
    if ann is None:
        return False
    # Handle Annotated[T, Depends(...)] or Request / Response / Session / *Dep types.
    if isinstance(ann, ast.Subscript):
        if _call_name(ann.value) == "Annotated" and isinstance(ann.slice, ast.Tuple):
            for elt in ann.slice.elts[1:]:
                if _is_di_default(elt):
                    return True
    name = _call_name(ann)
    if name.endswith("Dep") or name in (
        "Request",
        "Response",
        "BackgroundTasks",
        "WebSocket",
        "Session",
        "AsyncSession",
    ):
        return True
    return False


def _type_names_from_expr(expr: ast.expr | None) -> list[str]:
    """Extract referenced model class names from a type annotation (skipping primitives & containers)."""
    if expr is None:
        return []
    found: list[str] = []
    if isinstance(expr, ast.Name):
        if expr.id not in _PRIMITIVE_TYPES and expr.id[:1].isupper():
            found.append(expr.id)
    elif isinstance(expr, ast.Attribute):
        if expr.attr not in _PRIMITIVE_TYPES and expr.attr[:1].isupper():
            found.append(expr.attr)
    elif isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        tok = expr.value.strip().split("[", 1)[0].split(".", 1)[-1]
        if tok and tok not in _PRIMITIVE_TYPES and tok[:1].isupper():
            found.append(tok)
    elif isinstance(expr, ast.Subscript):
        # Unwrap list[Model], Optional[Model], Annotated[Model, ...], Page[Model]
        outer = _call_name(expr.value)
        if (
            outer == "Annotated"
            and isinstance(expr.slice, ast.Tuple)
            and expr.slice.elts
        ):
            found.extend(_type_names_from_expr(expr.slice.elts[0]))
        else:
            if (
                outer
                not in (
                    "list",
                    "List",
                    "Sequence",
                    "Optional",
                    "Union",
                    "dict",
                    "Dict",
                    "set",
                    "Set",
                    "tuple",
                    "Tuple",
                )
                and outer[:1].isupper()
                and outer not in _PRIMITIVE_TYPES
            ):
                found.append(outer)
            found.extend(_type_names_from_expr(expr.slice))
    elif isinstance(expr, ast.Tuple):
        for elt in expr.elts:
            found.extend(_type_names_from_expr(elt))
    elif isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
        found.extend(_type_names_from_expr(expr.left))
        found.extend(_type_names_from_expr(expr.right))
    return found


def _extract_request_model(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Identify the primary Pydantic/dataclass/TypedDict request body model on a route handler."""
    args = fn.args
    pos_args = list(args.posonlyargs) + list(args.args)
    defaults = [None] * (len(pos_args) - len(args.defaults)) + list(args.defaults)
    for arg, default in zip(pos_args, defaults, strict=False):
        if arg.arg in _SKIP_PARAM_NAMES:
            continue
        if _is_di_default(default) or _is_di_annotation(arg.annotation):
            continue
        names = _type_names_from_expr(arg.annotation)
        if names:
            return names[0]
    for kwarg, default in zip(args.kwonlyargs, args.kw_defaults, strict=False):
        if kwarg.arg in _SKIP_PARAM_NAMES:
            continue
        if _is_di_default(default) or _is_di_annotation(kwarg.annotation):
            continue
        names = _type_names_from_expr(kwarg.annotation)
        if names:
            return names[0]
    return ""


def _extract_response_model(
    dec: ast.Call, fn: ast.FunctionDef | ast.AsyncFunctionDef
) -> str:
    rm_expr = _extract_keyword(dec, "response_model")
    if rm_expr is not None:
        names = _type_names_from_expr(rm_expr)
        if names:
            return names[0]
    if fn.returns is not None:
        names = _type_names_from_expr(fn.returns)
        if names:
            return names[0]
    return ""


def _extract_handler_params(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[str, ...]:
    args = fn.args
    pos_args = list(args.posonlyargs) + list(args.args)
    defaults = [None] * (len(pos_args) - len(args.defaults)) + list(args.defaults)
    params: list[str] = []

    for arg, default in zip(pos_args, defaults, strict=False):
        if arg.arg in _SKIP_PARAM_NAMES:
            continue
        if _is_di_default(default) or _is_di_annotation(arg.annotation):
            continue
        params.append(arg.arg)

    for kwarg, default in zip(args.kwonlyargs, args.kw_defaults, strict=False):
        if kwarg.arg in _SKIP_PARAM_NAMES:
            continue
        if _is_di_default(default) or _is_di_annotation(kwarg.annotation):
            continue
        params.append(kwarg.arg)

    return tuple(params[:8])


def _extract_keyword(call: ast.Call, name: str) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


_PY_ROUTE_METHOD_BYTES: Final[tuple[bytes, ...]] = (
    b".get(",
    b".post(",
    b".put(",
    b".patch(",
    b".delete(",
    b".options(",
    b".head(",
    b".trace(",
    b".api_route(",
    b".websocket(",
)


_TOP_ASSIGN_RE: Final = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*\s*(?::\s*[^=\n]+)?=\s*(?:APIRouter\b|FastAPI\b|f?['\"]|settings\.)"
)
_TOP_INCLUDE_RE: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\.include_router\s*\(")
_TOP_IMPORT_RE: Final = re.compile(r"^(?:from\s+[.\w]+\s+import\b|import\s+\w+)")


def _compact_ast_skeleton(text: str) -> tuple[str, list[int]]:
    """Extract only route-relevant top-level constructs into a compact Python snippet with exact line mapping.

    Skips docstrings, Pydantic models, and handler bodies cleanly so `ast.parse` parses
    100+ route files in <100ms total while keeping 100% pure-AST expression/signature
    parsing and exact original line numbers via `line_map`.
    """
    lines = text.splitlines()
    out: list[str] = []
    line_map: list[int] = [0]
    n = len(lines)
    i = 0

    def _emit(src_line: str, orig_lineno: int) -> None:
        out.append(src_line)
        line_map.append(orig_lineno)

    def _collect_balanced(start_idx: int) -> tuple[list[tuple[str, int]], int]:
        first = lines[start_idx]
        if (
            '"""' not in first
            and "'''" not in first
            and "#" not in first
            and first.count("(") == first.count(")")
            and first.count("[") == first.count("]")
            and first.count("{") == first.count("}")
        ):
            return [(first, start_idx + 1)], start_idx + 1
        chunk: list[tuple[str, int]] = []
        depth = 0
        idx = start_idx
        in_triple: str | None = None
        while idx < n:
            cur = lines[idx]
            chunk.append((cur, idx + 1))
            j = 0
            L = len(cur)
            in_str: str | None = None
            while j < L:
                if in_triple is not None:
                    if cur[j : j + 3] == in_triple:
                        in_triple = None
                        j += 3
                        continue
                    if cur[j] == "\\":
                        j += 2
                        continue
                    j += 1
                    continue
                if in_str is not None:
                    if cur[j] == "\\":
                        j += 2
                        continue
                    if cur[j] == in_str:
                        in_str = None
                    j += 1
                    continue
                ch = cur[j]
                if ch == "#":
                    break
                if cur[j : j + 3] in ('"""', "'''"):
                    in_triple = cur[j : j + 3]
                    j += 3
                    continue
                if ch in ("'", '"'):
                    in_str = ch
                elif ch in "([{":
                    depth += 1
                elif ch in ")]}":
                    depth = max(0, depth - 1)
                j += 1
            idx += 1
            if depth == 0 and in_triple is None:
                break
        return chunk, idx

    in_doc: str | None = None
    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Track top-level multiline string literals / module docstrings so prose inside them is skipped.
        if in_doc is not None:
            if in_doc in line:
                # Count unescaped occurrences to see if closed on this line.
                if line.count(in_doc) % 2 == 1:
                    in_doc = None
            i += 1
            continue
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if line[0] in (" ", "\t"):
            i += 1
            continue
        if stripped.startswith(('"""', "'''", 'r"""', "r'''", 'f"""', "f'''")):
            q = '"""' if '"""' in stripped[:4] else "'''"
            if stripped.count(q) == 1:
                in_doc = q
            i += 1
            continue

        # 1. Imports
        if _TOP_IMPORT_RE.match(line):
            chunk, i = _collect_balanced(i)
            for s, ln in chunk:
                _emit(s, ln)
            continue

        # 2. Route decorators (ONLY `@var.<http_method>(...)`) + their `def`/`async def` header!
        if line.startswith("@"):
            dec_chunks: list[tuple[str, int]] = []
            has_route_dec = False
            j = i
            while j < n and lines[j].startswith("@"):
                is_route = _PY_DECORATOR_RE.match(lines[j]) is not None
                chunk, j = _collect_balanced(j)
                if is_route:
                    has_route_dec = True
                    dec_chunks.extend(chunk)
                while j < n and (
                    not lines[j].strip() or lines[j].strip().startswith("#")
                ):
                    j += 1
            if has_route_dec and j < n and lines[j].startswith(("def ", "async def ")):
                sig_start = j
                sig_chunk, j = _collect_balanced(j)
                for s, ln in dec_chunks:
                    _emit(s, ln)
                for s, ln in sig_chunk:
                    _emit(s, ln)
                if sig_chunk and sig_chunk[-1][0].split("#", 1)[0].rstrip().endswith(
                    ":"
                ):
                    _emit("    pass", sig_start + 1)
                while j < n and (not lines[j].strip() or lines[j][0] in (" ", "\t")):
                    j += 1
            i = max(i + 1, j)
            continue

        # 3. Settings / Config classes only
        if line.startswith("class "):
            if "Settings" in line or "Config" in line:
                _emit(line, i + 1)
                i += 1
                added_body = False
                while i < n and (not lines[i].strip() or lines[i][0] in (" ", "\t")):
                    sl = lines[i].strip()
                    if (
                        sl
                        and "=" in sl
                        and ('"' in sl or "'" in sl)
                        and not sl.startswith("#")
                    ):
                        _emit(lines[i], i + 1)
                        added_body = True
                    i += 1
                if not added_body:
                    _emit("    pass", i)
            else:
                i += 1
                while i < n and (not lines[i].strip() or lines[i][0] in (" ", "\t")):
                    i += 1
            continue

        # 4. Top-level router/app definitions, include_router calls, or string prefix assignments
        if _TOP_INCLUDE_RE.match(line) or _TOP_ASSIGN_RE.match(line):
            chunk, i = _collect_balanced(i)
            # Only emit simple string/router/app assignments (skip multiline triple-quoted prose)
            if not any('"""' in s or "'''" in s for s, _ in chunk):
                for s, ln in chunk:
                    _emit(s, ln)
            continue

        # 5. Plain top-level functions: skip unless body contains include_router / FastAPI / APIRouter / route decorators!
        if line.startswith(("def ", "async def ")):
            j = i + 1
            keep_fn = False
            while j < n and (not lines[j].strip() or lines[j][0] in (" ", "\t")):
                if (
                    "include_router" in lines[j]
                    or "FastAPI(" in lines[j]
                    or "APIRouter(" in lines[j]
                    or _PY_DECORATOR_RE.search(lines[j])
                ):
                    keep_fn = True
                j += 1
            if keep_fn:
                for k in range(i, j):
                    if lines[k].strip():
                        _emit(lines[k], k + 1)
            i = j
            continue

        i += 1

    return "\n".join(out) + "\n", line_map


def _parse_python_module(
    rel_path: str,
    text: str,
    global_settings: Mapping[str, str],
) -> _PyModuleInfo | None:
    line_map: list[int] | None = None
    has_factory_hint = "include_router" in text or "FastAPI(" in text
    try:
        skel, lmap = _compact_ast_skeleton(text)
        try:
            tree = ast.parse(skel, filename=rel_path)
            line_map = lmap
        except SyntaxError:
            tree = ast.parse(text, filename=rel_path)
            line_map = None
    except SyntaxError:
        return None

    mod_name = _path_to_module(rel_path)
    is_pkg = rel_path.replace("\\", "/").endswith("/__init__.py")
    constants: dict[str, str] = {}
    settings_attrs: dict[str, str] = {}
    routers: dict[str, str] = {}
    apps: set[str] = set()
    imports: dict[str, tuple[str, str]] = {}
    routes: list[_PyRouteDef] = []
    includes: list[_PyInclude] = []

    # Pass 1: collect imports, string constants, Settings class attributes, and FastAPI/APIRouter vars.
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".", 1)[0]
                imports[local] = (alias.name, "")
        elif isinstance(node, ast.ImportFrom):
            base_mod = _resolve_relative_module(
                mod_name, is_pkg, node.level, node.module
            )
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                imports[local] = (base_mod, alias.name)
        elif isinstance(node, ast.ClassDef):
            for stmt in node.body:
                if (
                    isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.target, ast.Name)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                ):
                    settings_attrs[stmt.target.id] = stmt.value.value
                elif (
                    isinstance(stmt, ast.Assign)
                    and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                ):
                    settings_attrs[stmt.targets[0].id] = stmt.value.value

    merged_settings = {**global_settings, **settings_attrs}

    # Walk module body in order so variable prefixes defined right before `include_router` resolve!
    def _inspect_stmts(stmts: Sequence[ast.stmt]) -> None:
        for node in stmts:
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                var = node.targets[0].id
                val = node.value
                sval = _eval_str_expr(val, constants, merged_settings)
                if sval is not None:
                    constants[var] = sval
                elif isinstance(val, ast.Call):
                    cname = _call_name(val.func)
                    if cname == "APIRouter":
                        pref_expr = _extract_keyword(val, "prefix")
                        pref = (
                            _eval_str_expr(pref_expr, constants, merged_settings) or ""
                        )
                        routers[var] = pref
                    elif cname == "FastAPI":
                        pref_expr = _extract_keyword(val, "root_path")
                        pref = (
                            _eval_str_expr(pref_expr, constants, merged_settings) or ""
                        )
                        routers[var] = pref
                        apps.add(var)
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.value is not None
            ):
                var = node.target.id
                sval = _eval_str_expr(node.value, constants, merged_settings)
                if sval is not None:
                    constants[var] = sval
                elif isinstance(node.value, ast.Call):
                    cname = _call_name(node.value.func)
                    if cname == "APIRouter":
                        pref_expr = _extract_keyword(node.value, "prefix")
                        routers[var] = (
                            _eval_str_expr(pref_expr, constants, merged_settings) or ""
                        )
                    elif cname == "FastAPI":
                        pref_expr = _extract_keyword(node.value, "root_path")
                        routers[var] = (
                            _eval_str_expr(pref_expr, constants, merged_settings) or ""
                        )
                        apps.add(var)
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                _inspect_call(node.value)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _inspect_function(node)
                # Only scan inside function bodies in files that mount routers / build apps.
                if has_factory_hint:
                    _inspect_stmts(node.body)
            elif isinstance(node, (ast.If, ast.Try, ast.With)):
                _inspect_stmts(node.body)
                if isinstance(node, (ast.If, ast.Try)):
                    _inspect_stmts(node.orelse)
                if isinstance(node, ast.Try):
                    for h in node.handlers:
                        _inspect_stmts(h.body)
                    _inspect_stmts(node.finalbody)

    def _resolve_target_ref(expr: ast.expr) -> tuple[str, str] | None:
        """Resolve an include_router(target, ...) expression to (module_name, router_var)."""
        if isinstance(expr, ast.Name):
            var = expr.id
            if var in routers:
                return mod_name, var
            if var in imports:
                imp_mod, imp_attr = imports[var]
                if imp_attr:
                    # Could be `from pkg.sub import router as sub_router` OR `from pkg import sub`
                    return imp_mod, imp_attr
                return imp_mod, "router"
            return mod_name, var
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
            base = expr.value.id
            attr = expr.attr
            if base in imports:
                imp_mod, imp_attr = imports[base]
                full_mod = (
                    f"{imp_mod}.{imp_attr}"
                    if imp_mod and imp_attr
                    else (imp_attr or imp_mod)
                )
                return full_mod, attr
            return base, attr
        return None

    def _inspect_call(call: ast.Call) -> None:
        if (
            not isinstance(call.func, ast.Attribute)
            or call.func.attr != "include_router"
        ):
            return
        if not isinstance(call.func.value, ast.Name):
            return
        parent_var = call.func.value.id
        target_expr = call.args[0] if call.args else _extract_keyword(call, "router")
        if target_expr is None:
            return
        resolved = _resolve_target_ref(target_expr)
        if resolved is None:
            return
        pref_expr = _extract_keyword(call, "prefix")
        pref = _eval_str_expr(pref_expr, constants, merged_settings) or ""
        includes.append(
            _PyInclude(
                parent_var=parent_var,
                target_module=resolved[0],
                target_var=resolved[1],
                prefix=pref,
            )
        )

    def _inspect_function(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for dec in fn.decorator_list:
            if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                continue
            method_attr = dec.func.attr.lower()
            if method_attr not in _ALL_ROUTE_DECORATORS:
                continue
            if not isinstance(dec.func.value, ast.Name):
                continue
            rvar = dec.func.value.id
            path_expr = dec.args[0] if dec.args else _extract_keyword(dec, "path")
            subpath = _eval_str_expr(path_expr, constants, merged_settings)
            if subpath is None:
                subpath = ""
            methods: list[str] = []
            if method_attr == "api_route":
                m_expr = _extract_keyword(dec, "methods")
                if isinstance(m_expr, (ast.List, ast.Tuple, ast.Set)):
                    for elt in m_expr.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            methods.append(elt.value.upper())
                if not methods:
                    methods = ["GET"]
            elif method_attr == "websocket":
                methods = ["WS"]
            else:
                methods = [method_attr.upper()]
            orig_line = (
                line_map[fn.lineno]
                if line_map is not None and 0 <= fn.lineno < len(line_map)
                else fn.lineno
            )
            routes.append(
                _PyRouteDef(
                    router_var=rvar,
                    methods=tuple(methods),
                    subpath=subpath,
                    handler=fn.name,
                    params=_extract_handler_params(fn),
                    file=rel_path,
                    line=orig_line,
                    request_model=_extract_request_model(fn),
                    response_model=_extract_response_model(dec, fn),
                )
            )

    _inspect_stmts(tree.body)
    return _PyModuleInfo(
        module=mod_name,
        rel_path=rel_path,
        constants=constants,
        settings_attrs=settings_attrs,
        routers=routers,
        apps=apps,
        imports=imports,
        routes=routes,
        includes=includes,
    )


def _resolve_python_routes(
    py_sources: Mapping[str, str],
    repo_label: str,
) -> list[RouteEntry]:
    """Parse all candidate Python files and recursively resolve FastAPI/Starlette prefix chains."""
    # First quick scan for Settings/config string constants (e.g. API_V1_STR = "/api/v1").
    global_settings: dict[str, str] = {}
    candidates: list[tuple[str, str]] = []
    for rel, text in sorted(py_sources.items()):
        if "BaseSettings" in text or rel.endswith(("config.py", "settings.py")):
            parsed = _parse_python_module(rel, text, {})
            if parsed is not None:
                global_settings.update(parsed.settings_attrs)
                global_settings.update(parsed.constants)
        if any(tok in text for tok in _PY_FAST_TOKENS) or _PY_DECORATOR_RE.search(text):
            candidates.append((rel, text))

    modules: dict[str, _PyModuleInfo] = {}
    for rel, text in candidates:
        info = _parse_python_module(rel, text, global_settings)
        if info is not None:
            modules[info.module] = info

    # Map every (module, router_var) node -> its own prefix, routes, and outgoing includes.
    def _lookup_node(target_mod: str, target_var: str) -> tuple[str, str] | None:
        # Case 1: exact module match with var
        mod_info = modules.get(target_mod)
        if mod_info is not None:
            if (
                target_var in mod_info.routers
                or any(r.router_var == target_var for r in mod_info.routes)
                or any(inc.parent_var == target_var for inc in mod_info.includes)
            ):
                return target_mod, target_var
            # Case 1b: target_var was re-exported inside `target_mod` via import
            if target_var in mod_info.imports:
                im, ia = mod_info.imports[target_var]
                if im and ia:
                    sub = f"{im}.{ia}"
                    if sub in modules:
                        return sub, "router"
                    if im in modules:
                        return im, ia
        # Case 2: `from pkg.routes import users` -> `users` is a submodule `pkg.routes.users`
        sub_mod = f"{target_mod}.{target_var}" if target_mod else target_var
        if sub_mod in modules:
            return sub_mod, "router"
        # Case 3: suffix match when source root sits under `src/` (e.g. `src.app.routes.x` vs `app.routes.x`)
        suffix = "." + target_mod
        for mname, minfo in modules.items():
            if mname.endswith(suffix):
                if target_var in minfo.routers or any(
                    r.router_var == target_var for r in minfo.routes
                ):
                    return mname, target_var
        sub_suffix = "." + sub_mod
        for mname in modules:
            if mname.endswith(sub_suffix):
                return mname, "router"
        return None

    edges: dict[tuple[str, str], list[tuple[tuple[str, str], str]]] = {}
    mounted_targets: set[tuple[str, str]] = set()
    all_nodes: set[tuple[str, str]] = set()

    for mname, info in modules.items():
        for rvar in info.routers:
            all_nodes.add((mname, rvar))
        for rdef in info.routes:
            all_nodes.add((mname, rdef.router_var))
        for inc in info.includes:
            src = (mname, inc.parent_var)
            all_nodes.add(src)
            dst = _lookup_node(inc.target_module, inc.target_var)
            if dst is not None:
                edges.setdefault(src, []).append((dst, inc.prefix))
                mounted_targets.add(dst)
                all_nodes.add(dst)

    # Roots: FastAPI app instances, plus any parent router with outgoing includes that is never included itself.
    app_roots = {
        (mname, app_var) for mname, info in modules.items() for app_var in info.apps
    }
    includer_roots = {src for src in edges if src not in mounted_targets}
    roots = sorted(app_roots | includer_roots)

    entries: list[RouteEntry] = []
    seen_emitted: set[tuple[str, str, str, str, int]] = set()
    visited_nodes: set[tuple[str, str]] = set()

    def _walk(
        node: tuple[str, str],
        acc_prefix: str,
        stack: set[tuple[str, str]],
        *,
        mounted: bool,
    ) -> None:
        if node in stack:
            return
        stack.add(node)
        visited_nodes.add(node)
        mname, rvar = node
        info = modules.get(mname)
        if info is None:
            stack.remove(node)
            return
        own_prefix = info.routers.get(rvar, "")
        cur_prefix = (
            _join_paths(acc_prefix, own_prefix) if (acc_prefix or own_prefix) else ""
        )

        for rdef in info.routes:
            if rdef.router_var != rvar:
                continue
            full_path = _join_paths(cur_prefix, rdef.subpath)
            for method in rdef.methods:
                dedup = (method, full_path, rdef.handler, rdef.file, rdef.line)
                if dedup in seen_emitted:
                    continue
                seen_emitted.add(dedup)
                entries.append(
                    RouteEntry(
                        method=method,
                        path=full_path,
                        handler=rdef.handler,
                        params=rdef.params,
                        file=rdef.file,
                        line=rdef.line,
                        repo=repo_label,
                        framework="fastapi",
                        mounted=mounted,
                        request_model=rdef.request_model,
                        response_model=rdef.response_model,
                    )
                )

        for dst, inc_prefix in edges.get(node, ()):
            next_prefix = (
                _join_paths(cur_prefix, inc_prefix)
                if (cur_prefix or inc_prefix)
                else ""
            )
            _walk(dst, next_prefix, stack, mounted=mounted)

        stack.remove(node)

    for root in roots:
        _walk(root, "", set(), mounted=True)

    # Emit any standalone/unmounted routers with their own APIRouter(prefix=...).
    for node in sorted(all_nodes - visited_nodes):
        _walk(node, "", set(), mounted=False)

    return entries


def _nextjs_url_from_rel(rel_path: str) -> str | None:
    """Convert `app/(group)/api/users/[id]/route.ts` or `src/app/.../page.tsx` to its mounted URL."""
    norm = rel_path.replace("\\", "/")
    parts = norm.split("/")
    app_idx: int | None = None
    for i, part in enumerate(parts):
        if part == "app" and (
            i == 0
            or parts[i - 1] in ("src", "web", "frontend")
            or (i >= 2 and parts[i - 2] == "apps")
        ):
            app_idx = i
            break
    if app_idx is None:
        return None
    segments: list[str] = []
    for seg in parts[app_idx + 1 : -1]:
        if seg.startswith("(") and seg.endswith(")"):
            # Route groups do not contribute to URL paths.
            continue
        if seg.startswith("@"):
            # Parallel route slot names do not contribute to URL paths.
            continue
        segments.append(seg)
    return "/" + "/".join(segments) if segments else "/"


nextjs_url_from_rel = _nextjs_url_from_rel


def _resolve_js_ts_routes(
    js_sources: Mapping[str, str],
    repo_label: str,
) -> list[RouteEntry]:
    """Discover Next.js App Router (`route.ts(x)`, `page.ts(x)`) and Express/Hono routes."""
    entries: list[RouteEntry] = []
    seen: set[tuple[str, str, str, str, int]] = set()

    # Track basic Express/Hono mount prefixes: router_var -> mounted prefix
    mount_prefixes: dict[str, str] = {}
    for _rel, text in js_sources.items():
        if ".use(" in text or ".route(" in text:
            for m in _EXPRESS_MOUNT_RE.finditer(text):
                prefix = m.group(3).strip()
                target = m.group(4).strip().split(".")[-1]
                if prefix.startswith("/"):
                    mount_prefixes[target] = prefix

    for rel, text in sorted(js_sources.items()):
        fname = Path(rel).name
        # 1. Next.js App Router API route handlers
        if fname in ("route.ts", "route.tsx", "route.js", "route.mjs"):
            url = _nextjs_url_from_rel(rel)
            if url is not None:
                for lineno, line in enumerate(text.splitlines(), start=1):
                    m = _NEXT_HANDLER_RE.match(line)
                    if m:
                        method = m.group(1).upper()
                        key = (method, url, method, rel, lineno)
                        if key not in seen:
                            seen.add(key)
                            entries.append(
                                RouteEntry(
                                    method=method,
                                    path=url,
                                    handler=method,
                                    params=(),
                                    file=rel,
                                    line=lineno,
                                    repo=repo_label,
                                    framework="nextjs",
                                    mounted=True,
                                )
                            )
                continue

        # 2. Next.js App Router pages
        if fname in ("page.ts", "page.tsx", "page.js", "page.jsx"):
            url = _nextjs_url_from_rel(rel)
            if url is not None:
                handler = "Page"
                lineno = 1
                for idx, line in enumerate(text.splitlines(), start=1):
                    m = _NEXT_PAGE_FN_RE.match(line)
                    if m:
                        handler = m.group(1) or "default"
                        lineno = idx
                        break
                key = ("PAGE", url, handler, rel, lineno)
                if key not in seen:
                    seen.add(key)
                    entries.append(
                        RouteEntry(
                            method="PAGE",
                            path=url,
                            handler=handler,
                            params=(),
                            file=rel,
                            line=lineno,
                            repo=repo_label,
                            framework="nextjs",
                            mounted=True,
                        )
                    )
                continue

        # 3. Express / Hono route calls (`app.get("/...", handler)` / `router.post(...)`)
        if not any(
            tok in text
            for tok in (".get(", ".post(", ".put(", ".patch(", ".delete(", ".all(")
        ):
            continue
        if not any(
            fw in text.lower() for fw in ("express", "hono", "router", "fastify")
        ):
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.lstrip()
            if stripped.startswith(("//", "*", "/*")):
                continue
            for m in _EXPRESS_ROUTE_RE.finditer(line):
                var_name = m.group(1)
                method = m.group(2).upper()
                sub = m.group(4)
                if not sub.startswith("/"):
                    continue
                prefix = mount_prefixes.get(var_name, "")
                full = _join_paths(prefix, sub)
                # Inspect the same line (+ next 2 lines) for typed TS request/response models.
                window = "\n".join(text.splitlines()[lineno - 1 : lineno + 2])
                req_m = ""
                resp_m = ""
                rm = _TS_EXPRESS_REQ_RES_RE.search(window)
                if rm:
                    cand = (rm.group(1) or rm.group(2) or "").strip()
                    if cand not in (
                        "Request",
                        "Response",
                        "NextRequest",
                        "NextResponse",
                        "Context",
                        "Any",
                    ):
                        req_m = cand
                resm = _TS_RETURN_MODEL_RE.search(window)
                if resm:
                    cand = (resm.group(1) or resm.group(2) or "").strip()
                    if cand not in (
                        "Request",
                        "Response",
                        "NextRequest",
                        "NextResponse",
                        "Void",
                        "Promise",
                    ):
                        resp_m = cand
                key = (method, full, var_name, rel, lineno)
                if key not in seen:
                    seen.add(key)
                    entries.append(
                        RouteEntry(
                            method=method,
                            path=full,
                            handler=f"{var_name}.{method.lower()}",
                            params=(),
                            file=rel,
                            line=lineno,
                            repo=repo_label,
                            framework="express/hono",
                            mounted=True,
                            request_model=req_m,
                            response_model=resp_m,
                        )
                    )
    return entries


def _py_bytes_relevant(
    raw: bytes, fname: str, *, include_schemas: bool = False
) -> bool:
    if fname in ("config.py", "settings.py"):
        return True
    if any(tok in raw for tok in _PY_FAST_BYTES):
        return True
    if include_schemas and any(tok in raw for tok in _SCHEMA_CLASS_HINT_BYTES):
        return True
    if b"@" in raw and any(m in raw for m in _PY_ROUTE_METHOD_BYTES):
        return _PY_DECORATOR_BYTES_RE.search(raw) is not None
    return False


def _read_working_tree_sources(
    repo: Path, *, include_schemas: bool = False
) -> tuple[dict[str, str], dict[str, str]]:
    """Fast working-tree read of candidate .py and .ts/.tsx/.js/.jsx/.mjs files."""
    py_sources: dict[str, str] = {}
    js_sources: dict[str, str] = {}
    root = repo.resolve()
    root_prefix = str(root) + os.sep
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")
        ]
        rel_dir = (
            dirpath[len(root_prefix) :].replace(os.sep, "/")
            if dirpath.startswith(root_prefix)
            else ""
        )
        for fname in filenames:
            dot = fname.rfind(".")
            if dot == -1:
                continue
            suffix = fname[dot:].lower()
            if suffix not in (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs"):
                continue
            if suffix == ".py":
                if fname.startswith("test_") or fname.endswith("_test.py"):
                    continue
            else:
                if ".test." in fname or ".spec." in fname:
                    continue
            full_str = os.path.join(dirpath, fname)
            try:
                raw = Path(full_str).read_bytes()
            except OSError:
                continue
            if len(raw) > 2 * 1024 * 1024:
                continue
            rel = f"{rel_dir}/{fname}" if rel_dir else fname
            if suffix == ".py":
                if _py_bytes_relevant(raw, fname, include_schemas=include_schemas):
                    py_sources[rel] = raw.decode("utf-8", errors="replace")
            else:
                js_sources[rel] = raw.decode("utf-8", errors="replace")
    return py_sources, js_sources


def _read_git_ref_sources(
    repo: Path, ref: str, *, include_schemas: bool = False
) -> tuple[dict[str, str], dict[str, str]]:
    """Read candidate route/schema source files directly from `ref` in O(1) subprocesses (ls-tree + cat-file --batch)."""
    ls = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", ref],
        capture_output=True,
        text=True,
        timeout=10,
        env=offline(),
        check=False,
    )
    if ls.returncode != 0:
        raise HarnessError("invalid_git_ref", detail={"repo": repo.name, "ref": ref})

    blobs: list[tuple[str, str, str]] = []  # (sha, rel, kind)
    for line in ls.stdout.splitlines():
        if "\t" not in line:
            continue
        meta, fpath = line.split("\t", 1)
        parts = meta.split()
        if len(parts) < 3 or parts[1] != "blob":
            continue
        path_parts = fpath.split("/")
        if any(seg in _SKIP_DIRS or seg.startswith(".") for seg in path_parts[:-1]):
            continue
        fname = path_parts[-1]
        suffix = Path(fname).suffix.lower()
        if suffix == ".py":
            if fname.startswith("test_") or fname.endswith("_test.py"):
                continue
            blobs.append((parts[2], fpath, "py"))
        elif suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs"):
            if ".test." in fname or ".spec." in fname:
                continue
            blobs.append((parts[2], fpath, "js"))

    if not blobs:
        return {}, {}

    batch_in = ("\n".join(sha for sha, _, _ in blobs) + "\n").encode("utf-8")
    cat = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        input=batch_in,
        capture_output=True,
        timeout=30,
        env=offline(),
        check=False,
    )
    if cat.returncode != 0:
        raise HarnessError(
            "git_cat_file_failed", detail={"repo": repo.name, "ref": ref}
        )

    raw = cat.stdout
    pos = 0
    py_sources: dict[str, str] = {}
    js_sources: dict[str, str] = {}
    for _, rel, kind in blobs:
        nl = raw.find(b"\n", pos)
        if nl == -1:
            break
        header = raw[pos:nl].decode("utf-8", errors="replace").split()
        pos = nl + 1
        if header[-1:] == ["missing"]:
            # Without it nobody can say which routes there are.
            raise HarnessError(
                "git_object_missing",
                paths=(repo, rel),
                detail={"repo": repo.name, "ref": ref},
            )
        if len(header) < 3 or header[1] != "blob":
            continue
        size = int(header[2])
        body_bytes = raw[pos : pos + size]
        pos += size + 1
        if size > 2 * 1024 * 1024:
            continue
        if kind == "py":
            fname = rel.rsplit("/", 1)[-1]
            if _py_bytes_relevant(body_bytes, fname, include_schemas=include_schemas):
                py_sources[rel] = body_bytes.decode("utf-8", errors="replace")
        else:
            js_sources[rel] = body_bytes.decode("utf-8", errors="replace")
    return py_sources, js_sources


load_repo_sources_from_fs = _read_working_tree_sources
load_repo_sources_at_ref = _read_git_ref_sources


def _extract_class_blocks_for_schemas(text: str) -> tuple[str, list[int]]:
    """Extract only top-level `class ...` blocks (with decorators) into a compact snippet preserving line numbers."""
    lines = text.splitlines()
    out: list[str] = []
    line_map: list[int] = [0]
    n = len(lines)
    i = 0
    while i < n:
        line = lines[i]
        if line.startswith("@dataclass") or line.startswith("@pydantic"):
            start = i
            while i < n and lines[i].startswith("@"):
                out.append(lines[i])
                line_map.append(i + 1)
                i += 1
            if i < n and lines[i].startswith("class "):
                out.append(lines[i])
                line_map.append(i + 1)
                i += 1
                added = False
                while i < n and (not lines[i].strip() or lines[i][0] in (" ", "\t")):
                    if lines[i].strip():
                        out.append(lines[i])
                        line_map.append(i + 1)
                        added = True
                    i += 1
                if not added:
                    out.append("    pass")
                    line_map.append(start + 1)
            continue
        if line.startswith("class "):
            cls_start = i
            out.append(line)
            line_map.append(i + 1)
            i += 1
            added = False
            while i < n and (not lines[i].strip() or lines[i][0] in (" ", "\t")):
                if lines[i].strip():
                    out.append(lines[i])
                    line_map.append(i + 1)
                    added = True
                i += 1
            if not added:
                out.append("    pass")
                line_map.append(cls_start + 1)
            continue
        i += 1
    return "\n".join(out) + "\n", line_map


def _field_default_info(val: ast.expr | None) -> tuple[bool, str]:
    """Return (required, default_repr) for a Pydantic/dataclass field assignment value."""
    if val is None:
        return True, ""
    if isinstance(val, ast.Call) and _call_name(val.func) in ("Field", "field"):
        if val.args:
            first = val.args[0]
            if isinstance(first, ast.Constant) and first.value is Ellipsis:
                return True, ""
            return False, ast.unparse(first)[:60]
        def_kw = _extract_keyword(val, "default")
        if def_kw is not None:
            if isinstance(def_kw, ast.Constant) and def_kw.value is Ellipsis:
                return True, ""
            return False, ast.unparse(def_kw)[:60]
        fac_kw = _extract_keyword(val, "default_factory")
        if fac_kw is not None:
            return False, f"factory({ast.unparse(fac_kw)[:40]})"
        return True, ""
    if isinstance(val, ast.Constant) and val.value is Ellipsis:
        return True, ""
    return False, ast.unparse(val)[:60]


def _extract_python_schemas(rel: str, text: str) -> dict[str, _PySchemaDef]:
    """Parse Pydantic BaseModel / dataclass / TypedDict / SQLModel classes from a Python module via AST."""
    if "class " not in text:
        return {}
    skel, lmap = _extract_class_blocks_for_schemas(text)
    if not skel.strip():
        return {}
    line_map: list[int] | None = lmap
    try:
        tree = ast.parse(skel, filename=rel)
    except SyntaxError:
        try:
            tree = ast.parse(text, filename=rel)
            line_map = None
        except SyntaxError:
            return {}
    mod = _path_to_module(rel)
    found: dict[str, _PySchemaDef] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        bases = tuple(_call_name(b) for b in node.bases if _call_name(b))
        is_dc = any(
            _call_name(d) == "dataclass"
            or (isinstance(d, ast.Call) and _call_name(d.func) == "dataclass")
            for d in node.decorator_list
        )
        if not is_dc and not bases:
            continue
        fields: list[_PySchemaField] = []
        for stmt in node.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                fname = stmt.target.id
                if fname.startswith("_") or fname in ("model_config", "Config"):
                    continue
                ann_str = ast.unparse(stmt.annotation)
                if ann_str.startswith("ClassVar"):
                    continue
                required, default_s = _field_default_info(stmt.value)
                refs = tuple(_type_names_from_expr(stmt.annotation))
                fields.append(
                    _PySchemaField(
                        name=fname,
                        type=ann_str,
                        required=required,
                        default=default_s,
                        ref_models=refs,
                    )
                )
        orig_line = (
            line_map[node.lineno]
            if line_map is not None and 0 <= node.lineno < len(line_map)
            else node.lineno
        )
        found[node.name] = _PySchemaDef(
            name=node.name,
            module=mod,
            file=rel,
            line=orig_line,
            bases=bases,
            fields=tuple(fields),
        )
    return found


def _extract_ts_schemas(rel: str, text: str) -> dict[str, _PySchemaDef]:
    """Parse TypeScript interface/type object shapes for JS/TS schema inspection."""
    if "interface " not in text and "type " not in text:
        return {}
    found: dict[str, _PySchemaDef] = {}
    for m in _TS_INTERFACE_RE.finditer(text):
        name = m.group(1)
        body = m.group(2)
        line = text[: m.start()].count("\n") + 1
        fields: list[_PySchemaField] = []
        for bline in body.splitlines():
            fm = _TS_FIELD_RE.match(bline)
            if not fm:
                continue
            fname = fm.group(1)
            opt = bool(fm.group(2))
            ftype = fm.group(3).strip().rstrip(";,")
            fields.append(
                _PySchemaField(
                    name=fname,
                    type=ftype,
                    required=not opt,
                    default="undefined" if opt else "",
                    ref_models=(),
                )
            )
        if fields:
            found[name] = _PySchemaDef(
                name=name,
                module="",
                file=rel,
                line=line,
                bases=(),
                fields=tuple(fields),
            )
    return found


extract_ts_schemas = _extract_ts_schemas


def _build_schema_index(
    py_sources: Mapping[str, str],
    js_sources: Mapping[str, str],
    needed_names: set[str],
) -> dict[str, list[_PySchemaDef]]:
    """Index schemas from files that mention any referenced model (or inherit/nest from them)."""
    index: dict[str, list[_PySchemaDef]] = {}
    parsed_files: set[str] = set()
    frontier = set(needed_names)
    # Up to 3 hops to pull in base classes & nested models cleanly without parsing unrelated files.
    for _ in range(3):
        if not frontier:
            break
        next_frontier: set[str] = set()
        for rel, text in py_sources.items():
            if rel in parsed_files or "class " not in text:
                continue
            if not any(f"class {name}" in text for name in frontier):
                continue
            parsed_files.add(rel)
            for sname, sdef in _extract_python_schemas(rel, text).items():
                index.setdefault(sname, []).append(sdef)
                for base in sdef.bases:
                    if base not in index and base not in (
                        "BaseModel",
                        "BaseSettings",
                        "TypedDict",
                        "SQLModel",
                        "object",
                    ):
                        next_frontier.add(base)
                for fld in sdef.fields:
                    for ref in fld.ref_models:
                        if ref not in index:
                            next_frontier.add(ref)
        for rel, text in js_sources.items():
            if rel in parsed_files:
                continue
            if not any(name in text for name in frontier):
                continue
            parsed_files.add(rel)
            for sname, sdef in _extract_ts_schemas(rel, text).items():
                index.setdefault(sname, []).append(sdef)
        frontier = next_frontier - set(index)
    return index


def _pick_schema_def(
    name: str,
    route_file: str,
    index: Mapping[str, list[_PySchemaDef]],
) -> _PySchemaDef | None:
    cands = index.get(name)
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    # Prefer definition in the exact same file, then same directory.
    for c in cands:
        if c.file == route_file:
            return c
    route_dir = route_file.rsplit("/", 1)[0] if "/" in route_file else ""
    for c in cands:
        if route_dir and c.file.startswith(route_dir + "/"):
            return c
    return cands[0]


def _resolve_schema_dict(
    name: str,
    route_file: str,
    index: Mapping[str, list[_PySchemaDef]],
    *,
    depth: int = 0,
    max_depth: int = 3,
    inherit_depth: int = 0,
    max_inherit_depth: int = 16,
    visited: frozenset[str] = frozenset(),
) -> dict[str, Any] | None:
    if (
        not name
        or name in visited
        or depth > max_depth
        or inherit_depth > max_inherit_depth
    ):
        return None
    sdef = _pick_schema_def(name, route_file, index)
    if sdef is None:
        return None
    next_visited = visited | {name}

    # Inherit fields from parent models first (child overrides parent field with same name).
    fields_by_name: dict[str, dict[str, Any]] = {}
    for base in sdef.bases:
        if base in ("BaseModel", "BaseSettings", "TypedDict", "SQLModel", "object"):
            continue
        parent_dict = _resolve_schema_dict(
            base,
            sdef.file,
            index,
            depth=depth,
            max_depth=max_depth,
            inherit_depth=inherit_depth + 1,
            max_inherit_depth=max_inherit_depth,
            visited=next_visited,
        )
        if parent_dict:
            for pf in cast(list[dict[str, Any]], parent_dict["fields"]):
                fields_by_name[str(pf["name"])] = pf

    for fld in sdef.fields:
        entry: dict[str, Any] = {
            "name": fld.name,
            "type": fld.type,
            "required": fld.required,
        }
        if not fld.required and fld.default:
            entry["default"] = fld.default
        if depth < max_depth and fld.ref_models:
            nested: dict[str, Any] = {}
            for ref in fld.ref_models:
                if ref in next_visited:
                    nested[ref] = {"cycle": True}
                    continue
                sub = _resolve_schema_dict(
                    ref,
                    sdef.file,
                    index,
                    depth=depth + 1,
                    max_depth=max_depth,
                    visited=next_visited,
                )
                if sub is not None:
                    nested[ref] = sub
            if nested:
                entry["nested"] = nested
        fields_by_name[fld.name] = entry

    return {
        "name": sdef.name,
        "file": sdef.file,
        "line": sdef.line,
        "fields": list(fields_by_name.values()),
    }


def _select_repos(workspace: Path, repo_rel: str) -> list[tuple[Path, str]]:
    ws = workspace.resolve()
    discovered = radar.discover_repos(ws)
    if repo_rel.strip():
        want = repo_rel.strip()
        for r in discovered:
            rel = "" if r == ws else r.relative_to(ws).as_posix()
            if want in (r.name, rel):
                return [(r, rel or r.name)]
        cand = (ws / want).resolve()
        if cand.is_dir():
            return [(cand, want)]
        raise HarnessError(
            "repo_not_found", detail={"repo": want, "workspace": str(ws)}
        )
    if discovered:
        return [
            (r, r.name if r == ws else r.relative_to(ws).as_posix()) for r in discovered
        ]
    return [(ws, ws.name)]


def load_workspace_source_snapshot(
    workspace: Path,
    *,
    repo_rel: str = "",
    ref: str = "",
    include_schemas: bool = True,
) -> dict[str, tuple[dict[str, str], dict[str, str]]]:
    """Load Python and JS/TS sources across selected repositories ONCE for shared AST analyses."""
    ws = workspace.resolve()
    targets = _select_repos(ws, repo_rel)
    snapshot: dict[str, tuple[dict[str, str], dict[str, str]]] = {}
    clean_ref = ref.strip()
    for repo_path, repo_label in targets:
        if clean_ref:
            snapshot[repo_label] = _read_git_ref_sources(
                repo_path, clean_ref, include_schemas=include_schemas
            )
        else:
            snapshot[repo_label] = _read_working_tree_sources(
                repo_path, include_schemas=include_schemas
            )
    return snapshot


def scan_routes(
    workspace: Path,
    *,
    repo_rel: str = "",
    ref: str = "",
    filter_text: str = "",
    include_schema: bool = False,
    preloaded_sources: dict[str, tuple[dict[str, str], dict[str, str]]] | None = None,
) -> dict[str, Any]:
    """Scan FastAPI/Starlette, Next.js App Router, and Express/Hono routes with optional payload schemas."""
    t0 = time.monotonic()
    ws = workspace.resolve()
    targets = _select_repos(ws, repo_rel)
    all_entries: list[RouteEntry] = []
    repo_sources: dict[str, tuple[dict[str, str], dict[str, str]]] = {}

    for repo_path, repo_label in targets:
        if preloaded_sources is not None and repo_label in preloaded_sources:
            py_src, js_src = preloaded_sources[repo_label]
        elif ref.strip():
            py_src, js_src = _read_git_ref_sources(
                repo_path, ref.strip(), include_schemas=include_schema
            )
        else:
            py_src, js_src = _read_working_tree_sources(
                repo_path, include_schemas=include_schema
            )
        if include_schema:
            repo_sources[repo_label] = (py_src, js_src)
        if py_src:
            all_entries.extend(_resolve_python_routes(py_src, repo_label))
        if js_src:
            all_entries.extend(_resolve_js_ts_routes(js_src, repo_label))

    all_entries.sort(key=lambda e: (e.repo, e.path, e.method, e.file, e.line))
    total_before_filter = len(all_entries)
    needle = filter_text.strip().lower()
    if needle:
        all_entries = [
            e
            for e in all_entries
            if needle in e.path.lower()
            or needle in e.handler.lower()
            or needle in e.file.lower()
            or needle in e.method.lower()
        ]

    if include_schema and all_entries:
        enriched: list[RouteEntry] = []
        # Build per-repo schema index only for models referenced by matched routes!
        by_repo_needed: dict[str, set[str]] = {}
        for e in all_entries:
            bucket = by_repo_needed.setdefault(e.repo, set())
            if e.request_model:
                bucket.add(e.request_model)
            if e.response_model:
                bucket.add(e.response_model)
        repo_indexes: dict[str, dict[str, list[_PySchemaDef]]] = {}
        for rlabel, needed in by_repo_needed.items():
            if needed and rlabel in repo_sources:
                py_s, js_s = repo_sources[rlabel]
                repo_indexes[rlabel] = _build_schema_index(py_s, js_s, needed)
        for e in all_entries:
            idx = repo_indexes.get(e.repo, {})
            req_s = (
                _resolve_schema_dict(e.request_model, e.file, idx)
                if e.request_model
                else None
            )
            resp_s = (
                _resolve_schema_dict(e.response_model, e.file, idx)
                if e.response_model
                else None
            )
            enriched.append(
                RouteEntry(
                    method=e.method,
                    path=e.path,
                    handler=e.handler,
                    params=e.params,
                    file=e.file,
                    line=e.line,
                    repo=e.repo,
                    framework=e.framework,
                    mounted=e.mounted,
                    request_model=e.request_model,
                    response_model=e.response_model,
                    request_schema=req_s,
                    response_schema=resp_s,
                )
            )
        all_entries = enriched

    duration_ms = round((time.monotonic() - t0) * 1000.0, 1)
    return {
        "ok": True,
        "workspace": str(ws),
        "repos": [label for _, label in targets],
        "ref": ref.strip() or "working-tree",
        "filter": filter_text.strip(),
        "include_schema": include_schema,
        "total_routes": total_before_filter,
        "matched_routes": len(all_entries),
        "duration_ms": duration_ms,
        "routes": [e.to_dict() for e in all_entries],
    }


def _is_parameter(seg: str) -> bool:
    return (
        (seg.startswith("{") and seg.endswith("}"))
        or (seg.startswith("[") and seg.endswith("]"))
        or seg.startswith(":")
    )


def _template_segments(route_path: str) -> list[str]:
    return [p for p in _join_paths(route_path).split("/") if p]


def _route_template_regex(route_path: str) -> re.Pattern[str]:
    """Compile a mounted backend route template into a regex matching concrete FE paths & `${...}` interpolations."""
    regex_parts: list[str] = []
    for seg in _template_segments(route_path):
        if _is_parameter(seg):
            regex_parts.append(r"[^/?#]+")
        else:
            regex_parts.append(re.escape(seg))
    return re.compile("^/" + "/".join(regex_parts) + "/?$")


def _normalize_fe_call_path(raw: str) -> str | None:
    text = raw.strip().split("?", 1)[0].split("#", 1)[0]
    if not text.startswith("/") or len(text) < 2:
        return None
    # Replace JS template literal expressions `${...}` with `{param}`
    text = re.sub(r"\$\{[^}]+\}", "{param}", text)
    # What is put in right behind a word or another value is a question, as in `/orders${query}`.
    text = re.sub(r"(?<=[A-Za-z0-9_}])\{param\}$", "", text)
    # Skip obvious static files / wildcards / single-char paths
    low = text.lower()
    if low.endswith(
        (
            ".png",
            ".jpg",
            ".jpeg",
            ".svg",
            ".ico",
            ".css",
            ".js",
            ".map",
            ".woff",
            ".woff2",
            ".pdf",
            ".html",
        )
    ):
        return None
    return _join_paths(text)


@dataclass(slots=True)
class _RouteNode:
    # None consumes one parameter. A star is a literal in the template regex.
    children: dict[str | None, _RouteNode] = field(
        default_factory=dict[str | None, "_RouteNode"]
    )
    endpoint: tuple[re.Pattern[str], dict[int | None, set[str]]] | None = None

    def matching_children(self, segment: str, last: bool) -> Iterator[_RouteNode]:
        if literal := self.children.get(segment):
            yield literal
        # The regex ends in /?$ and can also finish before a final newline.
        if last and segment.endswith("\n"):
            if segment == "\n":
                yield self
            elif literal := self.children.get(segment[:-1]):
                yield literal
        if segment and "?" not in segment and "#" not in segment:
            if parameter := self.children.get(None):
                yield parameter


class _RouteIndex:
    """Exact paths plus a trie that visits only compatible template prefixes."""

    def __init__(self, path_methods: dict[str, set[str]]) -> None:
        self.exact: dict[str, set[str]] = {}
        self.dynamic = _RouteNode()
        for path, methods in path_methods.items():
            norm = _join_paths(path)
            parts = [p for p in norm.split("/") if p]
            if not any(_is_parameter(s) or "*" in s for s in parts):
                self.exact.setdefault(norm, set()).update(methods)
                continue
            node = self.dynamic
            for segment in _template_segments(norm):
                key = None if _is_parameter(segment) else segment
                if key not in node.children:
                    node.children[key] = _RouteNode()
                node = node.children[key]
            if node.endpoint is None:
                node.endpoint = _route_template_regex(norm), {}
            # Preserve the old length check before the regex's second path
            # normalization (which can strip whitespace exposed by a slash).
            unrestricted = _is_parameter(parts[0]) or "*" in norm or "..." in norm
            length = None if unrestricted else len(parts)
            _, methods_by_length = node.endpoint
            methods_by_length.setdefault(length, set()).update(methods)

    def match(self, call_path: str) -> tuple[bool, set[str]]:
        norm = _join_paths(call_path)
        exact = self.exact.get(norm)
        matched = exact is not None
        methods = set(exact or ())
        # A literal and a parameter may both match. Visit each reachable node
        # once, without recursion or a scan of unrelated literal siblings.
        nodes = [self.dynamic]
        parts = norm.split("/")[1:]
        for i, segment in enumerate(parts):
            nodes = [
                child
                for node in nodes
                for child in node.matching_children(segment, i == len(parts) - 1)
            ]
            if not nodes:
                break
        for node in nodes:
            if node.endpoint is None:
                continue
            pattern, methods_by_length = node.endpoint
            if pattern.match(norm):
                for length in (None, len(parts)):
                    if (verbs := methods_by_length.get(length)) is not None:
                        matched = True
                        methods.update(verbs)
        return matched, methods


normal = _normalize_fe_call_path


class Addresses:
    """The routes of a program by their address, for whoever has the call of a screen in hand."""

    def __init__(self, known: Mapping[tuple[str, str], str]) -> None:
        self.known: dict[str, dict[str, list[str]]] = {}
        for (path, method), key in known.items():
            for said in {_join_paths(path), _join_paths(re.sub(r"^/api(?:/v\d+)?(?=/)", "", path))}:  # fmt: skip
                shape = self._shape(said)
                self.known.setdefault(shape, {}).setdefault(method, []).append(key)

    @staticmethod
    def _shape(path: str) -> str:
        return "/".join("{}" if _is_parameter(one) else one for one in _join_paths(path).split("/"))  # fmt: skip

    def of(self, address: str, method: str) -> list[str]:
        """The one that is asked. Without a method it's asked for something, if the address can do that."""
        for said in (address, re.sub(r"^/api(?:/v\d+)?(?=/)", "", address)):
            some = self.known.get(self._shape(said))
            if some:
                hits = some.get(method) or some.get("ALL") or some.get("ANY")
                return hits or ([] if method else some.get("GET") or [key for keys in some.values() for key in keys])  # fmt: skip
        return []


def check_route_callers(
    workspace: Path,
    *,
    backend_repo: str = "",
    frontend_repo: str = "",
    ref: str = "",
    backend_ref: str = "",
    base_ref: str = "",
    preloaded_sources: dict[str, tuple[dict[str, str], dict[str, str]]] | None = None,
    name_closest: bool = True,
) -> dict[str, Any]:
    """Cross-repo FE↔BE contract drift check: flag frontend API call sites not backed by mounted backend routes.

    When `backend_ref` is supplied (e.g. a candidate commit SHA), backend routes
    are resolved from `backend_ref` via batched git reads while frontend callers are inspected from
    `ref` or the working tree.
    """
    t0 = time.monotonic()
    ws = workspace.resolve()
    repos = _select_repos(ws, "")
    backend_entries: list[RouteEntry] = []
    fe_sources_by_repo: dict[str, dict[str, str]] = {}
    backend_labels: list[str] = []
    frontend_labels: list[str] = []
    eff_be_ref = backend_ref.strip() or ref.strip()
    eff_fe_ref = ref.strip()

    # Single-pass per-(repo_label, ref) source memoization so same-repo BE+FE never loads blobs twice!
    src_cache: dict[tuple[str, str], tuple[dict[str, str], dict[str, str]]] = {}

    def _get_src(
        repo_path: Path, label: str, target_ref: str
    ) -> tuple[dict[str, str], dict[str, str]]:
        key = (label, target_ref)
        if key in src_cache:
            return src_cache[key]
        if (
            not target_ref
            and preloaded_sources is not None
            and label in preloaded_sources
        ):
            val = preloaded_sources[label]
        elif target_ref:
            val = _read_git_ref_sources(repo_path, target_ref)
        else:
            val = _read_working_tree_sources(repo_path)
        src_cache[key] = val
        return val

    backend_js_repos: set[str] = set()
    for repo_path, label in repos:
        is_be = not backend_repo or backend_repo in (label, repo_path.name)
        is_fe = not frontend_repo or frontend_repo in (label, repo_path.name)
        if is_be:
            py_src, be_js_src = _get_src(repo_path, label, eff_be_ref)
            be_found = False
            if py_src:
                be_routes = _resolve_python_routes(py_src, label)
                if be_routes:
                    backend_entries.extend(be_routes)
                    be_found = True
            if eff_be_ref:
                # Always mark candidate backend repo so working-tree BFF routes NEVER satisfy callers
                # even when the candidate commit deleted the final JS/TS route file!
                backend_js_repos.add(label)
            if be_js_src:
                be_js_routes = [
                    e
                    for e in _resolve_js_ts_routes(be_js_src, label)
                    if e.method != "PAGE" and e.mounted
                ]
                if be_js_routes:
                    backend_entries.extend(be_js_routes)
                    backend_js_repos.add(label)
                    be_found = True
            if be_found and label not in backend_labels:
                backend_labels.append(label)
        if is_fe:
            _, js_src = _get_src(repo_path, label, eff_fe_ref)
            if js_src:
                # Skip generated files and scripts for caller drift checks.
                filtered_js = {
                    rel: body
                    for rel, body in js_src.items()
                    if ".generated." not in rel
                    and not rel.endswith(".d.ts")
                    and not rel.startswith(("scripts/", "contracts/"))
                }
                if filtered_js:
                    fe_sources_by_repo[label] = filtered_js
                    frontend_labels.append(label)

    # Only MOUNTED backend routes (plus Next.js own API BFF routes for repos not already scanned at `backend_ref`) count as valid endpoints!
    valid_path_methods: dict[str, set[str]] = {}

    def _register_valid(route_path: str, method: str) -> None:
        m = method.upper()
        norm_p = _join_paths(route_path)
        valid_path_methods.setdefault(norm_p, set()).add(m)
        stripped = re.sub(r"^/api/v\d+", "", norm_p)
        if stripped and stripped != norm_p:
            valid_path_methods.setdefault(_join_paths(stripped), set()).add(m)

    mounted_backend = [e for e in backend_entries if e.mounted]
    for e in mounted_backend:
        _register_valid(e.path, e.method)
    for label, js_src in fe_sources_by_repo.items():
        if label in backend_js_repos:
            continue
        for e in _resolve_js_ts_routes(js_src, label):
            if e.method != "PAGE" and e.mounted:
                _register_valid(e.path, e.method)

    route_index = _RouteIndex(valid_path_methods)
    sorted_backend_paths = sorted({e.path for e in mounted_backend})
    # Precompute O(1) first-segment set so non-/api/ caller filtering never scans all backend paths per call!
    known_first_segs: set[str] = set()
    for bp in sorted_backend_paths:
        bsegs = [s for s in bp.split("/") if s]
        if len(bsegs) >= 2:
            known_first_segs.add(bsegs[0])
            if (
                bsegs[0] == "api"
                and len(bsegs) >= 3
                and re.fullmatch(r"v\d+", bsegs[1])
            ):
                known_first_segs.add(bsegs[2])

    # If base_ref is specified, compute mounted routes removed between base_ref and current backend tree/ref.
    removed_routes: set[str] = set()
    if base_ref.strip() and (backend_labels or backend_js_repos):
        base_paths: set[str] = set()
        for repo_path, label in repos:
            if label not in backend_labels and label not in backend_js_repos:
                continue
            try:
                bpy, bjs = _read_git_ref_sources(repo_path, base_ref.strip())
                for e in _resolve_python_routes(bpy, label):
                    if e.mounted:
                        base_paths.add(_join_paths(e.path))
                for e in _resolve_js_ts_routes(bjs, label):
                    if e.method != "PAGE" and e.mounted:
                        base_paths.add(_join_paths(e.path))
            except HarnessError:
                continue
        cur_paths = {_join_paths(e.path) for e in mounted_backend}
        removed_routes = base_paths - cur_paths

    removed_match_paths: dict[str, set[str]] = {}
    for rp in removed_routes:
        removed_match_paths[_join_paths(rp)] = {"ANY"}
        stripped = re.sub(r"^/api/v\d+", "", rp)
        if stripped and stripped != rp:
            removed_match_paths[_join_paths(stripped)] = {"ANY"}
    removed_index = _RouteIndex(removed_match_paths)

    checked_calls = 0
    drift: list[dict[str, Any]] = []
    seen_drift: set[tuple[str, str, int, str, str]] = set()
    for fe_label, js_src in sorted(fe_sources_by_repo.items()):
        for rel, text in sorted(js_src.items()):
            if (
                "/api/" not in text
                and "fetch(" not in text
                and "apiFetch(" not in text
                and "axios." not in text
            ):
                continue
            bases = dict(_FE_BASE_RE.findall(text))
            for lineno, line in enumerate(text.splitlines(), start=1):
                ls = line.lstrip()
                if ls.startswith(("//", "*", "/*")):
                    continue
                line = re.sub(
                    r"\$\{([^{}`]*)\}", lambda m: bases.get(m[1], "${x}"), line
                )
                found_calls: list[tuple[str, str]] = []  # (method_or_empty, raw_path)
                opt_method_m = _FETCH_METHOD_OPT_RE.search(line)
                opt_method = opt_method_m.group(1).upper() if opt_method_m else ""
                for m in _FE_API_CALL_RE.finditer(line):
                    verb = (m.group(1) or "").upper()
                    if verb == "REQUEST":
                        verb = ""
                    found_calls.append((verb or opt_method, m.group(3)))
                for m in _FE_API_PREFIX_RE.finditer(line):
                    found_calls.append((opt_method, m.group(2)))
                line_entries: dict[str, str] = {}
                for meth, raw_path in found_calls:
                    norm = _normalize_fe_call_path(raw_path)
                    if norm is None:
                        continue
                    if norm not in line_entries or (meth and not line_entries[norm]):
                        line_entries[norm] = meth
                for norm, call_method in line_entries.items():
                    # Only validate paths that clearly target API endpoints (avoiding generic UI router paths like `/settings`).
                    if not (
                        norm.startswith("/api/")
                        or any(norm.startswith(p) for p in ("/v1/", "/v2/"))
                    ):
                        segs = [s for s in norm.split("/") if s]
                        if len(segs) < 2 or segs[0] not in known_first_segs:
                            continue
                    checked_calls += 1
                    path_matched, matched_methods = route_index.match(norm)
                    method_ok = (
                        not call_method
                        or "ALL" in matched_methods
                        or "ANY" in matched_methods
                        or call_method in matched_methods
                    )
                    if not path_matched or not method_ok:
                        dkey = (fe_label, rel, lineno, call_method, norm)
                        if dkey in seen_drift:
                            continue
                        seen_drift.add(dkey)
                        # Of all that is done here this takes by far the longest.
                        closest = difflib.get_close_matches(
                            norm, sorted_backend_paths if name_closest else (), 2, 0.45
                        )
                        empty_methods: set[str] = set()
                        removed_hit, _removed_methods = (
                            removed_index.match(norm)
                            if not path_matched
                            else (False, empty_methods)
                        )
                        drift.append(
                            {
                                "repo": fe_label,
                                "file": rel,
                                "line": lineno,
                                "method": call_method,
                                "call_path": norm,
                                "reason": (
                                    "method_mismatch"
                                    if path_matched and not method_ok
                                    else "missing_route"
                                ),
                                "allowed_methods": sorted(matched_methods),
                                "removed_in_diff": removed_hit,
                                "closest_backend_routes": closest,
                            }
                        )

    duration_ms = round((time.monotonic() - t0) * 1000.0, 1)
    return {
        "ok": len(drift) == 0,
        "workspace": str(ws),
        "backend_repos": backend_labels,
        "frontend_repos": frontend_labels,
        "backend_routes": len(mounted_backend),
        "checked_callers": checked_calls,
        "broken_callers": drift,
        "removed_backend_routes": sorted(removed_routes),
        "duration_ms": duration_ms,
    }


# What a line has in it that names an address or calls one, in words that Git and Python both read.
_TOUCHES: Final = (
    r"""/api/|fetch\(|APIRouter|FastAPI\(|include_router|@[A-Za-z_]+\.(get|post|put|patch|delete|api_route)\("""
    r"""|\.(get|post|put|patch|delete)\( *["'`]/|export .*(GET|POST|PUT|PATCH|DELETE)"""
)


def broken_by(workspace: Path, changed: Mapping[Path, Sequence[str]]) -> list[dict[str, Any]]:  # fmt: skip
    """The calls of a screen for which the server has no address any more, or none yet, since these files were changed.
    What was broken before stays unsaid: nobody can mend it here, and a part of it is only read wrongly."""
    from harness_core import changed_findings

    now: dict[str, Any] = {}
    before: dict[str, Any] = {}
    plain = "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only"
    for repo, label in _select_repos(workspace, ""):
        files = changed.get(repo)
        if not files or not (base := changed_findings.base_of(repo)):
            continue
        touched = git(repo, "--literal-pathspecs", "diff", *plain, "-G", _TOUCHES, base, "--", *files)  # fmt: skip
        new = git(repo, "--literal-pathspecs", "ls-files", "-oz", "--", *files)
        texts = ((repo / os.fsdecode(one)).read_text(errors="replace") for one in new.split(b"\0") if one)  # fmt: skip
        if touched or any(re.search(_TOUCHES, text) for text in texts):
            now = now or load_workspace_source_snapshot(workspace, include_schemas=False)  # fmt: skip
            before[label] = tuple(
                {path: text for path, text in here.items() if path not in files}
                | {path: text for path, text in was.items() if path in files}
                for here, was in zip(
                    now[label], _read_git_ref_sources(repo, base), strict=True
                )  # fmt: skip
            )
    if not before:
        return []

    def look(at: dict[str, Any]) -> tuple[dict[Any, dict[str, Any]], set[str]]:
        calls = check_route_callers(workspace, preloaded_sources=at, name_closest=False)["broken_callers"]  # fmt: skip
        rows = scan_routes(workspace, preloaded_sources=at)["routes"]
        name = itemgetter("repo", "file", "method", "call_path")
        return {name(one): one for one in calls}, {row["path"] for row in rows}

    def meant(call: str, paths: set[str]) -> bool:
        # What a program puts in at run time can be any word, or a question behind the address.
        shape = re.escape(call).replace(re.escape("{param}"), "[^/]*")
        return any(re.fullmatch(shape, path) for path in paths)

    def place(repo: str, file: str) -> str:
        return f"{repo}/{file}" if (workspace / repo / file).is_file() else file

    (broken, here), (known, had) = look(now), look(now | before)
    return [
        one | {"file": place(one["repo"], one["file"])}
        for key, one in broken.items()
        if key not in known
        and (
            one["allowed_methods"]
            or meant(key[3], had - here)
            or not meant(key[3], here)
        )
    ]


def _format_schema_lines(
    label: str, schema: dict[str, Any], *, indent: str = "  "
) -> list[str]:
    lines = [f"{indent}{label} {schema['name']} ({schema['file']}:{schema['line']}):"]
    for fld in cast(list[dict[str, Any]], schema.get("fields", [])):
        req = (
            "required"
            if fld.get("required")
            else f"default={fld.get('default', 'None')}"
        )
        lines.append(f"{indent}  - {fld['name']}: {fld['type']} [{req}]")
        nested = cast(dict[str, Any], fld.get("nested") or {})
        for nname, nschema in nested.items():
            if isinstance(nschema, dict):
                nschema_d = cast(dict[str, Any], nschema)
                if nschema_d.get("cycle"):
                    lines.append(f"{indent}    -> {nname} (cycle)")
                else:
                    lines.extend(
                        _format_schema_lines(
                            "nested", nschema_d, indent=indent + "    "
                        )
                    )
    return lines


def format_routes_text(report: dict[str, Any]) -> str:
    routes: list[dict[str, Any]] = report["routes"]
    header = (
        f"Routes ({', '.join(report['repos'])} @ {report['ref']}): "
        f"{report['matched_routes']}/{report['total_routes']} route(s) in {report['duration_ms']}ms"
    )
    if not report["total_routes"]:
        return f"No route is read in {', '.join(report['repos'])}. Those of FastAPI, Starlette, Next.js, Express and Hono are."
    if not routes:
        return header + "\n  (no matching routes)"
    lines = [header]
    show_schema = bool(report.get("include_schema"))
    for r in routes:
        params = ", ".join(r["params"])
        sig = f"{r['handler']}({params})" if params else f"{r['handler']}()"
        unmounted = " [unmounted]" if not r.get("mounted", True) else ""
        lines.append(
            f"{r['method']:<6} {r['path']}  {sig}  {r['file']}:{r['line']}{unmounted}"
        )
        if show_schema:
            req_s = cast(dict[str, Any] | None, r.get("request_schema"))
            resp_s = cast(dict[str, Any] | None, r.get("response_schema"))
            if req_s:
                lines.extend(_format_schema_lines("request ", req_s))
            elif r.get("request_model"):
                lines.append(f"  request  {r['request_model']} (external/unresolved)")
            if resp_s:
                lines.extend(_format_schema_lines("response", resp_s))
            elif r.get("response_model"):
                lines.append(f"  response {r['response_model']} (external/unresolved)")
    return "\n".join(lines)


def format_caller_drift_text(report: dict[str, Any]) -> str:
    status = "OK" if report["ok"] else "DRIFT"
    broken = cast(list[dict[str, Any]], report["broken_callers"])
    lines = [
        f"Route callers ({status}): checked {report['checked_callers']} FE call site(s) "
        f"against {report['backend_routes']} BE route(s) in {report['duration_ms']}ms "
        f"({len(broken)} broken)"
    ]
    for item in broken[:25]:
        close = (
            f" (closest: {', '.join(item['closest_backend_routes'])})"
            if item.get("closest_backend_routes")
            else ""
        )
        rem = " [REMOVED]" if item.get("removed_in_diff") else ""
        lines.append(
            f"  [drift]{rem} {item['repo']}/{item['file']}:{item['line']} -> {item['call_path']}{close}"
        )
    if len(broken) > 25:
        lines.append(f"  (+{len(broken) - 25} more; use --json for full list)")
    return "\n".join(lines)
