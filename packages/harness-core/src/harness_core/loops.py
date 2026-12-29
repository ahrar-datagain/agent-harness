"""Whether a call in a Python loop is made once for each row, or its loop only waits, or goes through a list in the code, batches or stores."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator, Sequence
from typing import Final

type Loop = ast.For | ast.AsyncFor | ast.While | ast.comprehension

_CLOCKS: Final = frozenset(
    "monotonic monotonic_ns perf_counter perf_counter_ns time time_ns now".split()
)
_WAITS: Final = frozenset({"sleep", "wait", "wait_for"})
_NUMBERS: Final = frozenset({"float", "int", "max", "min", "round"})
_GROWS: Final = frozenset({"add", "append", "extend", "insert", "setdefault", "update"})
_BATCH: Final = 10
"""A `range` with at least such a step goes through batches."""
_CONSTANT: Final = re.compile(r"_*[A-Z][A-Z0-9_]+")
_TAKES: Final = frozenset(
    "advance get get_nowait next pop popitem popleft read readline recv send take".split()
)
"""Calls that can give something else each time, although they are given the same."""


def last_name(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _names(node: ast.AST, how: type[ast.expr_context] = ast.Load) -> Counter[str]:
    names = (n for n in ast.walk(node) if isinstance(n, ast.Name))
    return Counter(n.id for n in names if isinstance(n.ctx, how))


def _chain(node: ast.expr | None) -> Iterator[ast.expr]:
    """What a call is made on, step by step, from the last call back to the name it all begins with."""
    while node:
        yield node
        match node:
            case ast.Attribute(value=on) | ast.Subscript(value=on) | ast.Await(value=on) | ast.Call(func=on):  # fmt: skip
                node = on
            case _:
                node = None


def _place(node: ast.expr) -> str:
    """The name of a variable, or of an attribute with its dot. With brackets behind it, it is the same place."""
    while isinstance(node, ast.Subscript):
        node = node.value
    return f".{node.attr}" if isinstance(node, ast.Attribute) else last_name(node) or ""


def _bound(node: ast.AST) -> Iterator[tuple[str, ast.expr]]:
    """Each plain name that gets a value here, with that value. What a `with` opens is such a value too."""
    for n in ast.walk(node):
        match n:
            case ast.Assign(targets=[ast.Name(id=name)], value=value):
                yield name, value
            case ast.AnnAssign(target=ast.Name(id=name), value=ast.expr() as value):
                yield name, value
            case ast.NamedExpr(target=ast.Name(id=name), value=value):
                yield name, value
            case ast.withitem(optional_vars=ast.Name(id=name), context_expr=value):
                yield name, value
            case _:
                pass


def _touched(loop: ast.AST) -> set[str]:
    """What can be something else in the next round: names that get a value, and those that something is put into or taken from."""
    found = {*_names(loop, ast.Store)}
    for n in ast.walk(loop):
        match n:
            case ast.Attribute(ctx=ast.Store()) | ast.Subscript(ctx=ast.Store() | ast.Del()):  # fmt: skip
                found.add(_place(n))
            case ast.MatchAs(name=str(name)) | ast.MatchStar(name=str(name)):
                found.add(name)
            case ast.MatchMapping(rest=str(name)) | ast.ExceptHandler(name=str(name)):
                found.add(name)
            case ast.Expr(value=ast.Call(func=ast.Attribute(value=on))):
                found.add(_place(on))
            case ast.Call(func=ast.Attribute(value=on, attr=attr)) if attr in _TAKES:
                found.add(_place(on))
            case _:
                pass
    return found


def _by_the_clock(value: ast.expr, touched: set[str]) -> bool:
    """A time, or how much of it is left. Nothing that also says which row it is."""
    match value:
        case ast.Call(func=func) if last_name(func) in _CLOCKS:
            return True
        case ast.Call(func=ast.Name(id=name), args=args) if name in _NUMBERS:
            some = [arg for arg in args if not isinstance(arg, ast.Constant)]
            return bool(some) and all(_by_the_clock(arg, touched) for arg in some)
        case ast.BinOp(left=one, op=op, right=other):
            for its, rest in ((one, other), (other, one)):
                plain = not any(isinstance(n, (ast.Call, ast.Subscript)) for n in ast.walk(rest))  # fmt: skip
                still = isinstance(op, ast.Sub) or not touched & _names(rest).keys()
                if _by_the_clock(its, touched) and plain and still:
                    return True
            return False
        case _:
            return False


def _waits(loop: ast.AST, timed: set[str]) -> bool:
    for n in ast.walk(loop):
        if isinstance(n, ast.Call) and last_name(n.func) in _WAITS:
            return True
        if isinstance(n, ast.Compare) and (
            timed & _names(n).keys()
            or any(
                isinstance(c, ast.Call) and last_name(c.func) in _CLOCKS
                for c in ast.walk(n)
            )  # fmt: skip
        ):
            return True
    return False


def _asked_again(loop: ast.For | ast.AsyncFor | ast.While, call: ast.Call) -> bool:
    """Whether this call asks the same thing in each round, until it is there or the time is over."""
    if not isinstance(loop, ast.While) and not (
        isinstance(loop.iter, ast.Call)
        and last_name(loop.iter.func) in {"range", "count"}
    ):
        return False
    touched, stored, bound = _touched(loop), _names(loop, ast.Store), [*_bound(loop)]
    times = Counter(name for name, value in bound if _by_the_clock(value, touched))
    timed = {name for name, many in times.items() if many == stored[name]}
    if not _waits(loop, timed):
        return False
    once = {name: value for name, value in bound if stored[name] == 1}
    opened = {
        n.optional_vars.id
        for n in ast.walk(loop)
        if isinstance(n, ast.withitem)
        and isinstance(n.optional_vars, ast.Name)
        and n.optional_vars.id in once
        and not touched & _names(n.context_expr).keys()
    }

    def same(call: ast.Call) -> bool:
        if not call.args and not call.keywords:
            on = call.func.value if isinstance(call.func, ast.Attribute) else None
            on = once.get(on.id) if isinstance(on, ast.Name) else on
            on = on.value if isinstance(on, ast.Await) else on
            fetches = (last_name(call.func) or "").startswith(("fetch", "scalar"))
            return fetches and isinstance(on, ast.Call) and same(on)
        calls = (n for n in ast.walk(loop) if isinstance(n, ast.Call))
        whole = next(n for n in calls if any(part is call for part in _chain(n)))
        chain = [*_chain(whole)]
        if stored[last_name(chain[-1]) or ""] and last_name(chain[-1]) not in opened:
            return False
        inner = [n for n in ast.walk(whole) if not any(n is part for part in chain)]
        own = {name for n in inner if isinstance(n, ast.comprehension) for name in _names(n.target, ast.Store)}  # fmt: skip
        for n in inner:
            match n:
                case ast.Name() | ast.Attribute() if _place(n) in touched - timed - own:
                    return False
                case ast.Call(func=func, args=args, keywords=words) if last_name(
                    func
                ) in _TAKES or not (args or words):
                    return False
                case ast.NamedExpr():
                    return False
                case _:
                    pass
        return True

    return same(call)


def _literal(name: str, scope: ast.AST) -> ast.expr | None:
    """What this name stands for in its function, if that is written there once and nothing is put in later."""
    values = [value for its, value in _bound(scope) if its == name]
    if len(values) != 1 or _names(scope, ast.Store)[name] != 1:
        return None
    if any(isinstance(n, ast.Attribute | ast.Subscript) and _place(n.value) == name and (isinstance(n, ast.Subscript) and not isinstance(n.ctx, ast.Load) or isinstance(n, ast.Attribute) and n.attr in _GROWS) for n in ast.walk(scope)):  # fmt: skip
        return None
    match values[0]:
        case ast.Tuple(elts=[_, *_]) | ast.List(elts=[_, *_]) | ast.Set():
            return values[0]
        case ast.Dict(keys=[_, *_]):
            return values[0]
        case _:
            return None


def _no_rows(over: ast.expr, scope: ast.AST) -> bool:
    """Whether a loop over this goes through what the code itself names, or through batches."""
    match over:
        case ast.Constant():
            return True
        case ast.Tuple(elts=its) | ast.List(elts=its) | ast.Set(elts=its):
            more = [one.value for one in its if isinstance(one, ast.Starred)]
            return all(_no_rows(one, scope) for one in more)
        case ast.Dict(keys=keys):
            return None not in keys
        case ast.IfExp(body=one, orelse=other):
            return _no_rows(one, scope) and _no_rows(other, scope)
        case ast.BinOp(left=one, op=ast.Add() | ast.BitOr(), right=other):
            return _no_rows(one, scope) and _no_rows(other, scope)
        case ast.BinOp(left=one, op=ast.Sub()):
            return _no_rows(one, scope)
        case ast.Name(id=name) | ast.Attribute(attr=name) if _CONSTANT.fullmatch(name):
            return True
        case ast.Name(id=name):
            value = _literal(name, scope)
            return value is not None and _no_rows(value, scope)
        case ast.Call(func=func, args=[first, *_] as args):
            match last_name(func):
                case "batched":
                    return True
                case "range":
                    step = args[2] if len(args) == 3 else None
                    if isinstance(step, ast.Constant):
                        return isinstance(step.value, int) and step.value >= _BATCH
                    return isinstance(step, ast.Name | ast.Attribute) or all(isinstance(n, ast.Constant) for n in args)  # fmt: skip
                case "enumerate" | "reversed" | "sorted":
                    return _no_rows(first, scope)
                case "split" | "strip" | "rstrip":
                    return isinstance(func, ast.Attribute) and _no_rows(func.value, scope)  # fmt: skip
                case _:
                    return False
        case ast.Call(func=ast.Attribute(value=on, attr="items" | "keys" | "values" | "split" | "strip")):  # fmt: skip
            return _no_rows(on, scope)
        case _:
            return False


def _own_store(loop: ast.For | ast.AsyncFor | ast.comprehension, call: ast.Call) -> bool:  # fmt: skip
    """Whether each round asks a database of its own, so that no one question could be asked of all."""
    named = last_name(call.func) or ""
    if not (
        named.startswith("execute")
        and call.args
        or named.startswith(("fetch", "scalar"))
        or named == "commit"
    ):
        return False
    mine, size, bound = {*_names(loop.target, ast.Store)}, 0, [*_bound(loop)]
    bound += [(name, n.value) for n in ast.walk(loop) if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Tuple) for name in _names(n.targets[0], ast.Store)]  # fmt: skip
    while len(mine) > size:
        size = len(mine)
        mine |= {name for name, value in bound if mine & _names(value).keys()}
    return last_name([*_chain(call)][-1]) in mine


def _goes_on(block: Sequence[ast.AST], call: ast.Call, ends: tuple[type[ast.stmt], ...] = (ast.Return, ast.Raise, ast.Break)) -> bool | None:  # fmt: skip
    """Whether a loop can come round again after this call. None if the call isn't in this block."""
    for at, one in enumerate(block):
        if not any(n is call for n in ast.walk(one)):
            continue
        if isinstance(one, (ast.Return, ast.Raise)):
            return False
        loop = isinstance(one, (ast.For, ast.AsyncFor, ast.While))
        quiet = isinstance(one, ast.With) and "suppress" in {last_name(n.func) for item in one.items for n in ast.walk(item) if isinstance(n, ast.Call)}  # fmt: skip
        caught = isinstance(one, ast.Try) and one.handlers and any(n is call for part in one.body for n in ast.walk(part))  # fmt: skip
        blocks: list[list[ast.stmt]] = [part for name in ("body", "orelse", "finalbody") if isinstance(part := getattr(one, name, None), list)]  # fmt: skip
        blocks += [n.body for n in ast.iter_child_nodes(one) if isinstance(n, ast.ExceptHandler | ast.match_case)]  # fmt: skip
        its = (ast.Return, ast.Raise) if loop else ends
        if not quiet and not caught and False in [_goes_on(part, call, its) for part in blocks]:  # fmt: skip
            return False
        for n in block[at:]:
            if isinstance(n, ends):
                return False
            if any(isinstance(part, ast.Continue) for part in ast.walk(n)):
                return True
        return True
    return None


def per_row(loop: Loop, call: ast.Call, scope: ast.AST) -> bool:
    """Whether this loop makes the call for each of its rows. The scope is the function around it."""
    if not isinstance(loop, ast.While) and (
        _no_rows(loop.iter, scope) or _own_store(loop, call)
    ):
        return False
    if isinstance(loop, ast.comprehension):
        return True
    return _goes_on(loop.body, call) is not False and not _asked_again(loop, call)
